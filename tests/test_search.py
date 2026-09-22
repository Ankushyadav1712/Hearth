"""G1: finding what Hearth already knows (`hearth find`, hearth/sidekick.py).

The rules being pinned here are the ones a person would notice: what ranks above what, that a
search is never written down, and that nothing here consults a model or reaches the network.
"""

import time

import pytest

from hearth import cli, config, sidekick
from hearth.store import Store

NOW = time.time()
DAY = 86400


@pytest.fixture
def store():
    with Store() as s:
        yield s


def note(store, path, name, overview, updated=NOW, body=None, kb_dir=None):
    store.conn.execute(
        "INSERT INTO kb_notes (path, kind, name, overview, updated_at, deleted) "
        "VALUES (?,?,?,?,?,0)", (path, "topic", name, overview, updated))
    store.conn.commit()
    if body is not None and kb_dir is not None:
        file = kb_dir / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(body)


def item(store, title, summary, source="files", ts=NOW, verdict="keep"):
    store.conn.execute(
        "INSERT INTO items (source, source_key, content_hash, verdict, title, summary, "
        "topics, people, ts, processed_at, in_kb) VALUES (?,?,?,?,?,?,'','',?,?,0)",
        (source, f"{source}:{title}", title, verdict, title, summary, ts, ts))
    store.conn.commit()


def card(store, title, why, fp="f"):
    return store.add_card(title=title, why=why, action_type="create_note",
                          params={"title": title, "body": why}, sources=[], fingerprint=fp,
                          expires_at=NOW + DAY)


# --- the words ------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("Renée", ["renee"]),                       # accents fold away
    ("LEASE Deposit", ["lease", "deposit"]),
    ("lease—deposit", ["lease", "deposit"]),    # punctuation separates
    ("the flat's lease", ["the", "flats", "lease"]),
    ("a", ["a"]),                               # one letter is all there is: keep it
    ("a lease", ["lease"]),                     # otherwise the noise goes
    ("   ", []),
])
def test_what_counts_as_a_word(text, expected):
    assert sidekick.words(text) == expected


def test_a_search_with_no_words_finds_nothing_rather_than_everything(store):
    item(store, "Lease renewal", "the deposit is held")
    assert sidekick.search(store, "   ") == {"card": [], "note": [], "item": []}


# --- what ranks above what ------------------------------------------------------------------

def test_the_order_is_the_one_promised(store, tmp_path):
    """Phrase in a name, then phrase in a body, then every word in a name, then in a body,
    then any word at all."""
    kb = tmp_path / "kb"
    note(store, "Topics/Flat lease.md", "Flat lease", "about the place", kb_dir=kb,
         body="nothing else here")
    note(store, "Topics/Housing.md", "Housing", "", kb_dir=kb, body="the flat lease runs on")
    note(store, "Topics/Lease flat rules.md", "Lease flat rules", "", kb_dir=kb, body="rules")
    note(store, "Topics/Moving.md", "Moving", "", kb_dir=kb, body="the flat and the lease")
    note(store, "Topics/Deposit.md", "Deposit", "", kb_dir=kb, body="only the lease is here")
    names = [h.title for h in sidekick.search(store, "flat lease", kb_dir=kb)["note"]]
    assert names == ["Flat lease", "Housing", "Lease flat rules", "Moving", "Deposit"]


def test_the_newer_of_two_equals_comes_first(store, tmp_path):
    kb = tmp_path / "kb"
    note(store, "Topics/Old.md", "Old lease", "", updated=NOW - 30 * DAY, kb_dir=kb, body="x")
    note(store, "Topics/New.md", "New lease", "", updated=NOW, kb_dir=kb, body="x")
    assert [h.title for h in sidekick.search(store, "lease", kb_dir=kb)["note"]] == [
        "New lease", "Old lease"]


def test_nothing_that_does_not_match_comes_back(store, tmp_path):
    kb = tmp_path / "kb"
    note(store, "Topics/Cycling.md", "Cycling", "the new wheels", kb_dir=kb, body="rides")
    assert sidekick.search(store, "lease", kb_dir=kb)["note"] == []


# --- all three things it reads ---------------------------------------------------------------

def test_it_looks_in_cards_notes_and_items(store, tmp_path):
    kb = tmp_path / "kb"
    card(store, "Send the signed lease back", "the landlord asked twice")
    note(store, "Topics/Flat lease.md", "Flat lease", "the deposit", kb_dir=kb, body="lease")
    item(store, "Lease renewal", "signed copy attached")
    found = sidekick.search(store, "lease", kb_dir=kb)
    assert [h.title for h in found["card"]] == ["Send the signed lease back"]
    assert [h.title for h in found["note"]] == ["Flat lease"]
    assert [h.title for h in found["item"]] == ["Lease renewal"]


def test_junk_and_deleted_notes_and_cards_that_are_done_stay_out(store, tmp_path):
    kb = tmp_path / "kb"
    item(store, "Lease advert", "an advert", verdict="junk")
    item(store, "Lease letter", "from the landlord", verdict="sensitive")
    note(store, "Topics/Gone.md", "Gone lease", "", kb_dir=kb, body="x")
    store.conn.execute("UPDATE kb_notes SET deleted = 1 WHERE path = 'Topics/Gone.md'")
    done = card(store, "Lease card", "why")
    store.dismiss_card(done, stuck_after=0)
    found = sidekick.search(store, "lease", kb_dir=kb)
    assert [h.title for h in found["item"]] == ["Lease letter"]      # kept, and marked
    assert found["item"][0].sensitive is True
    assert found["note"] == [] and found["card"] == []


def test_a_note_whose_file_is_gone_does_not_stop_the_search(store, tmp_path):
    kb = tmp_path / "kb"
    note(store, "Topics/Missing.md", "Missing lease", "the overview still says lease")
    assert [h.title for h in sidekick.search(store, "lease", kb_dir=kb)["note"]] == [
        "Missing lease"]


# --- what you see ----------------------------------------------------------------------------

def test_the_snippet_shows_the_part_you_searched_for(store, tmp_path):
    kb = tmp_path / "kb"
    body = "x" * 400 + " the deposit is held until March " + "y" * 400
    note(store, "Topics/Flat.md", "Flat", "", kb_dir=kb, body=body)
    [hit] = sidekick.search(store, "deposit", kb_dir=kb)["note"]
    assert "deposit is held" in hit.snippet
    assert len(hit.snippet) <= sidekick.SNIPPET + 2          # the two ellipses
    assert "\n" not in hit.snippet


def test_hidden_characters_never_reach_the_terminal(store, tmp_path):
    kb = tmp_path / "kb"
    note(store, "Topics/Odd.md", "Odd‮lease", "", kb_dir=kb,
         body="the ​lease‮ is signed")
    [hit] = sidekick.search(store, "lease", kb_dir=kb)["note"]
    assert "‮" not in hit.title and "‮" not in hit.snippet
    assert "​" not in hit.snippet


def test_the_limit_is_per_section(store, tmp_path):
    kb = tmp_path / "kb"
    for i in range(15):
        item(store, f"Lease {i}", "about the lease", ts=NOW - i)
    assert len(sidekick.search(store, "lease", kb_dir=kb, limit=3)["item"]) == 3


# --- the index it searches through -----------------------------------------------------------

def test_a_note_edited_outside_hearth_is_found_by_its_new_words(store, tmp_path):
    """Notes are meant to be edited in Obsidian. The index notices by the file's timestamp,
    so what you wrote is findable and what you deleted is not."""
    import os

    kb = tmp_path / "kb"
    note(store, "Topics/Flat.md", "Flat", "", kb_dir=kb, body="the boiler was serviced")
    assert sidekick.search(store, "boiler", kb_dir=kb)["note"]

    file = kb / "Topics/Flat.md"
    file.write_text("the skylight was replaced")
    os.utime(file, (NOW + 10, NOW + 10))
    assert [h.title for h in sidekick.search(store, "skylight", kb_dir=kb)["note"]] == ["Flat"]
    assert sidekick.search(store, "boiler", kb_dir=kb)["note"] == []       # and the old words go


def test_a_note_that_is_gone_leaves_the_index(store, tmp_path):
    kb = tmp_path / "kb"
    note(store, "Topics/Flat.md", "Flat", "", kb_dir=kb, body="the deposit is held")
    assert sidekick.search(store, "deposit", kb_dir=kb)["note"]
    store.conn.execute("UPDATE kb_notes SET deleted = 1 WHERE path = 'Topics/Flat.md'")
    store.conn.commit()
    assert sidekick.search(store, "deposit", kb_dir=kb)["note"] == []
    assert store.conn.execute("SELECT COUNT(*) FROM note_search").fetchone()[0] == 0


def test_the_index_only_decides_what_to_look_at_not_what_wins(store, tmp_path):
    """Ranking is the promise; the index is only how the candidates are found. Emptying it
    must change nothing about the answer."""
    kb = tmp_path / "kb"
    note(store, "Topics/Flat lease.md", "Flat lease", "about the place", kb_dir=kb, body="x")
    note(store, "Topics/Housing.md", "Housing", "", kb_dir=kb, body="the flat lease runs on")
    note(store, "Topics/Moving.md", "Moving", "", kb_dir=kb, body="the flat and the lease")
    with_index = [h.title for h in sidekick.search(store, "flat lease", kb_dir=kb)["note"]]

    store.conn.execute("DELETE FROM note_search")     # as it is before the first search
    store.conn.commit()
    store.conn.execute("DROP TABLE note_search")      # and as it would be without FTS at all
    store.conn.commit()
    without = [h.title for h in sidekick.search(store, "flat lease", kb_dir=kb)["note"]]
    assert with_index == without == ["Flat lease", "Housing", "Moving"]


# --- what is never written down ---------------------------------------------------------------

def test_a_search_is_never_written_down(hearth_home, store, tmp_path, monkeypatch):
    """Not the words, not that it happened. A search leaves no trace to be read later."""
    kb = tmp_path / "kb"
    canary = "zzquixotic"
    note(store, "Topics/Flat.md", "Flat", f"the {canary} clause", kb_dir=kb, body="x")
    before = {p: p.read_bytes() for p in hearth_home.rglob("*") if p.is_file()}

    monkeypatch.setattr(config, "load", lambda *a, **kw: config.Config(kb_path=str(kb)))
    assert cli.main(["find", canary]) == 0

    after = {p: p.read_bytes() for p in hearth_home.rglob("*") if p.is_file()}
    # SQLite's -shm and -wal move when the database is merely opened; nothing durable may.
    changed = [str(p) for p in after
               if before.get(p) != after[p] and not p.name.endswith(("-shm", "-wal"))]
    assert changed == [], f"a search changed {changed}"
    gained = [str(p) for p in after
              if canary.encode() in after[p] and canary.encode() not in before.get(p, b"")]
    assert gained == [], f"the words reached {gained}"


def test_it_never_asks_a_model_or_the_network(store, tmp_path, monkeypatch):
    """The nightly run did the thinking; this only reads what it wrote."""
    import socket

    def refuse(*a, **kw):
        raise AssertionError("search tried to reach the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    kb = tmp_path / "kb"
    note(store, "Topics/Flat.md", "Flat", "the lease", kb_dir=kb, body="x")
    assert sidekick.search(store, "lease", kb_dir=kb)["note"]


# --- the command ------------------------------------------------------------------------------

def test_the_command_shows_each_kind_under_its_own_heading(hearth_home, store, tmp_path,
                                                           monkeypatch, capsys):
    kb = tmp_path / "kb"
    card(store, "Send the signed lease back", "the landlord asked twice")
    note(store, "Topics/Flat lease.md", "Flat lease", "the deposit is held", kb_dir=kb, body="x")
    item(store, "Lease renewal", "signed copy attached")
    monkeypatch.setattr(config, "load", lambda *a, **kw: config.Config(kb_path=str(kb)))

    assert cli.main(["find", "lease"]) == 0
    said = capsys.readouterr().out
    assert "Waiting" in said and "Notes" in said and "Read" in said
    assert "Send the signed lease back" in said and "Topics/Flat lease.md" in said
    assert "hearth cards show" in said                       # how to act on it


def test_the_command_says_so_when_it_knows_nothing(hearth_home, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "load", lambda *a, **kw: config.Config(kb_path=str(tmp_path)))
    assert cli.main(["find", "lease"]) == 0
    assert "Nothing about 'lease' yet" in capsys.readouterr().out


def test_the_command_asks_for_words(hearth_home, capsys):
    assert cli.main(["find"]) == 2
    assert "Say what to look for" in capsys.readouterr().err
