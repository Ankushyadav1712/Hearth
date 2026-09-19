import json

import pytest

from hearth import cli, config, pipeline, sources
from hearth.llm import LocalLLMError
from hearth.sources.base import Batch, Item
from hearth.store import Store
from test_triage import FakeModel, keep


class ListSource(sources.Source):
    def __init__(self, name, items, cursor="c1", error=None):
        self.name = name
        self.items = items
        self.cursor = cursor
        self.error = error
        self.seen_cursors = []

    def status(self):
        return sources.AVAILABLE

    def read(self, cursor):
        self.seen_cursors.append(cursor)
        if self.error:
            raise self.error
        return Batch(list(self.items), self.cursor, list(getattr(self, "notes", [])),
                     gone=list(getattr(self, "gone", [])))


def mk(key, text="text", source="files"):
    return Item(source, key, "file", key, text, 1_750_000_000)


@pytest.fixture
def store():
    with Store() as s:
        yield s


def run(store, srcs, model, **kw):
    return pipeline.ingest(config.load(), store, model, source_map=srcs, **kw)


def test_ingest_stores_verdicts_and_advances_cursor(store):
    src = ListSource("files", [mk("a"), mk("b"), mk("c")])
    model = FakeModel(keep(title="A"), {"verdict": "junk"}, {"verdict": "sensitive"})
    result = run(store, {"files": src}, model)

    assert result.status == "ok"
    assert result.counters["keep"] == 1 and result.counters["junk"] == 1
    assert result.counters["sensitive"] == 1 and result.counters["files.read"] == 3
    assert store.get_pointer("files") == "c1"
    assert [i["title"] for i in store.kept_items()] == ["A"]
    run_row = store.recent("runs")[0]
    assert run_row["status"] == "ok" and json.loads(run_row["counters"])["processed"] == 3


def test_unchanged_items_are_skipped(store):
    src = ListSource("files", [mk("a")])
    run(store, {"files": src}, FakeModel(keep()))
    model = FakeModel(keep())
    result = run(store, {"files": src}, model)
    assert model.calls == [] and result.counters["unchanged"] == 1
    assert src.seen_cursors == [None, "c1"]


def test_changed_item_is_retriaged(store):
    run(store, {"files": ListSource("files", [mk("a", "v1")])}, FakeModel(keep(summary="v1 s")))
    run(store, {"files": ListSource("files", [mk("a", "v2")])}, FakeModel(keep(summary="v2 s")))
    assert [i["summary"] for i in store.kept_items()] == ["v2 s"]


def test_limit_stops_without_advancing_cursor(store):
    src = ListSource("files", [mk("a"), mk("b"), mk("c")])
    result = run(store, {"files": src}, FakeModel(keep()), limit=2)
    assert result.stopped_early and result.status == "stopped"
    assert result.counters["processed"] == 2
    assert store.get_pointer("files") is None

    result = run(store, {"files": src}, FakeModel(keep()), limit=2)
    assert result.counters["processed"] == 1 and result.counters["unchanged"] == 2
    assert store.get_pointer("files") == "c1"


def test_model_down_stops_everything(store):
    files = ListSource("files", [mk("a"), mk("b")])
    notes = ListSource("notes", [mk("n", source="notes")])
    model = FakeModel(keep(), LocalLLMError("Ollama unreachable"))
    result = run(store, {"files": files, "notes": notes}, model)
    assert result.errors == {"files": "Ollama unreachable"}
    assert result.model_down and result.status == "model-down"
    assert store.get_pointer("files") is None
    assert notes.seen_cursors == []
    assert len(store.kept_items()) == 1


def test_unavailable_source_is_skipped(store):
    broken = ListSource("notes", [], error=sources.SourceUnavailable(sources.NEEDS_FDA))
    files = ListSource("files", [mk("a")])
    messages = []
    result = run(store, {"notes": broken, "files": files}, FakeModel(keep()),
                 progress=lambda msg, item, out: messages.append(msg))
    assert "notes" in result.errors and result.counters["keep"] == 1
    assert result.status == "partial"
    assert any("skipped" in m for m in messages)


def test_only_filter(store):
    files = ListSource("files", [mk("a")])
    notes = ListSource("notes", [mk("n", source="notes")])
    run(store, {"files": files, "notes": notes}, FakeModel(keep()), only=["notes"])
    assert files.seen_cursors == [] and notes.seen_cursors == [None]


def test_none_cursor_is_not_stored(store):
    run(store, {"files": ListSource("files", [], cursor=None)}, FakeModel(keep()))
    assert store.get_pointer("files") is None


def test_all_failed_status(store):
    broken = ListSource("notes", [], error=sources.SourceUnavailable(sources.NOT_FOUND))
    assert run(store, {"notes": broken}, FakeModel(keep())).status == "failed"


# --- CLI ------------------------------------------------------------------------------------

@pytest.fixture
def fake_ollama(monkeypatch):
    model = FakeModel(keep(title="Lisbon flights", summary="The user booked Lisbon flights.",
                           topics=["Lisbon Trip"], people=["Sam"]),
                      {"verdict": "sensitive"})
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: model)
    return model


def test_cli_ingest_and_items(hearth_home, fake_ollama, capsys):
    docs = hearth_home / "Documents"
    docs.mkdir()
    (docs / "trip.md").write_text("Flights to Lisbon booked for October with Sam.")
    (docs / "zz-secret-diagnosis.md").write_text("A medical note that must never be printed.")

    assert cli.main(["ingest"]) == 0
    out = capsys.readouterr().out
    assert "+ Lisbon flights" in out
    assert "(sensitive)" in out and "diagnosis" not in out
    assert "Kept 1, junk 0, sensitive 1" in out

    assert cli.main(["items"]) == 0
    out = capsys.readouterr().out
    assert "1 kept · 0 junk · 1 sensitive" in out
    assert "Lisbon flights  #Lisbon Trip" in out and "people: Sam" in out

    assert cli.main(["items", "--source", "notes"]) == 0
    assert "Lisbon" not in capsys.readouterr().out


def test_cli_ingest_reports_model_down(hearth_home, monkeypatch, capsys):
    (hearth_home / "Documents").mkdir()
    (hearth_home / "Documents" / "a.md").write_text("Some document with enough text.")
    monkeypatch.setattr("hearth.llm.OllamaClient",
                        lambda cfg: FakeModel(LocalLLMError("Ollama unreachable at x")))
    assert cli.main(["ingest", "--limit", "5"]) == 1
    assert "Ollama unreachable" in capsys.readouterr().err


def test_cli_ingest_limit_message(hearth_home, fake_ollama, capsys):
    docs = hearth_home / "Documents"
    docs.mkdir()
    for n in range(3):
        (docs / f"d{n}.md").write_text(f"Document number {n} with enough text in it.")
    assert cli.main(["ingest", "--limit", "1"]) == 0
    assert "Stopped at --limit 1" in capsys.readouterr().out


def test_model_down_is_flagged(store):
    files = ListSource("files", [mk("a")])
    result = run(store, {"files": files}, FakeModel(LocalLLMError("Ollama unreachable")))
    assert result.model_down and result.status == "model-down"
    assert store.recent("runs")[0]["status"] == "model-down"


def test_blocked_source_with_nothing_new_is_partial_and_explained(store, monkeypatch):
    """The real-world case: files had nothing new, Notes lacked Full Disk Access."""
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    files = ListSource("files", [])
    notes = ListSource("notes", [], error=sources.SourceUnavailable(sources.NEEDS_FDA, "/x.sqlite"))
    result = run(store, {"files": files, "notes": notes}, FakeModel(keep()))
    assert result.status == "partial"
    assert "Full Disk Access" in result.errors["notes"] and "iTerm" in result.errors["notes"]
    row = store.recent("runs")[0]
    assert row["status"] == "partial"
    assert "iTerm" in json.loads(row["counters"])["problems"]["notes"]


# --- summaries ------------------------------------------------------------------------------

def summary_cfg(**chats):
    cfg = config.load()
    for name, include in chats.items():
        cfg.sources[name] = config.SourceConfig(enabled=True, include_chats=include)
    return cfg


def test_summary_nothing_new_with_no_chats_selected(store):
    """The real case: everything already processed and WhatsApp on with no chats picked."""
    cfg = summary_cfg(whatsapp=[])
    srcs = {"files": ListSource("files", [mk("a")]), "notes": ListSource("notes", [])}
    run(store, srcs, FakeModel(keep()))
    result = run(store, srcs, FakeModel(keep()))
    lines = pipeline.summarize(result, cfg)
    assert lines[0] == "Nothing new since the last run."
    assert lines[1] == "Up to date: files, Apple Notes."
    assert lines[2].startswith("WhatsApp: no chats selected yet")
    assert "hearth sources chats whatsapp" in lines[2]


def test_summary_with_new_items(store):
    cfg = summary_cfg(whatsapp=["Mom"])
    result = run(store, {"files": ListSource("files", [mk("a"), mk("b")])},
                 FakeModel(keep(), {"verdict": "junk"}))
    lines = pipeline.summarize(result, cfg)
    assert lines == ["Read 2 new item(s): kept 1, junk 1, sensitive 0."]


def test_summary_reports_problems(store, monkeypatch):
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    broken = ListSource("notes", [], error=sources.SourceUnavailable(sources.NEEDS_FDA))
    result = run(store, {"notes": broken}, FakeModel(keep()))
    lines = pipeline.summarize(result, config.load())
    assert "Nothing new" not in " ".join(lines)
    assert lines[-1].startswith("Apple Notes: needs Full Disk Access") and "iTerm" in lines[-1]


def test_summary_mentions_limit(store):
    result = run(store, {"files": ListSource("files", [mk("a"), mk("b")])}, FakeModel(keep()),
                 limit=1)
    assert pipeline.summarize(result, config.load())[-1].startswith("Stopped at the item limit")


def test_unexpected_database_error_names_only_its_type(store):
    """A sqlite error message can quote the row's own text; only the type may be kept."""
    import sqlite3 as _sqlite3
    broken = ListSource("mail", [], error=_sqlite3.OperationalError(
        "Could not decode column 'body' with text 'passcode 918273'"))
    files = ListSource("files", [mk("a")])
    result = run(store, {"mail": broken, "files": files}, FakeModel(keep()))
    assert result.errors == {"mail": "could not be read (OperationalError)"}
    assert result.counters["keep"] == 1 and result.status == "partial"
    assert "918273" not in store.recent("runs")[0]["counters"]


def test_item_with_corrupt_date_is_skipped_not_fatal(store):
    bad = Item("files", "bad", "file", "t", "text", float("1e300"))
    good = mk("good")
    result = run(store, {"files": ListSource("files", [bad, good])}, FakeModel(keep()))
    assert result.counters["unusable"] == 1 and result.counters["keep"] == 1
    assert result.status == "ok"


def test_hearths_own_database_errors_are_not_disguised(store, monkeypatch):
    import sqlite3 as _sqlite3

    def broken(name):
        raise _sqlite3.DatabaseError("database disk image is malformed")
    monkeypatch.setattr(store, "get_pointer", broken)
    with pytest.raises(_sqlite3.DatabaseError):
        run(store, {"files": ListSource("files", [mk("a")])}, FakeModel(keep()))


def test_programming_errors_surface(store):
    import sqlite3 as _sqlite3
    buggy = ListSource("notes", [], error=_sqlite3.ProgrammingError("bindings"))
    with pytest.raises(_sqlite3.ProgrammingError):
        run(store, {"notes": buggy}, FakeModel(keep()))


def test_unchanged_item_gets_its_new_date_without_being_judged_again(store):
    first = Item("calendar", "series", "event", "Standup", "Repeats: daily, 09:00", 1000.0)
    run(store, {"calendar": ListSource("calendar", [first])}, FakeModel(keep()))
    moved = Item("calendar", "series", "event", "Standup", "Repeats: daily, 09:00", 2000.0)
    model = FakeModel(keep())
    result = run(store, {"calendar": ListSource("calendar", [moved])}, model)
    assert model.calls == [] and result.counters["unchanged"] == 1
    assert store.conn.execute("SELECT ts FROM items").fetchone()[0] == 2000.0


def test_model_down_while_reading_stops_the_run_and_keeps_the_cursor(store):
    """The images source uses the local model while reading (descriptions)."""
    store.set_pointer("images", "c0")
    images = ListSource("images", [], error=LocalLLMError("Ollama unreachable at x: ConnectError"))
    later = ListSource("notes", [mk("a", source="notes")])
    result = run(store, {"images": images, "notes": later}, FakeModel(keep()))
    assert result.model_down and result.status == "model-down"
    assert result.errors == {"images": "Ollama unreachable at x: ConnectError"}
    assert store.get_pointer("images") == "c0" and later.seen_cursors == []
    [row] = store.recent("runs", 1)
    assert row["status"] == "model-down"


def test_source_notes_reach_the_summary_and_the_run_log(store):
    src = ListSource("images", [mk("a", source="images")])
    src.notes = ["3 image(s) are only in iCloud, so they were left there."]
    result = run(store, {"images": src}, FakeModel(keep()))
    lines = pipeline.summarize(result, config.load())
    assert lines[-1] == "images: 3 image(s) are only in iCloud, so they were left there."
    [row] = store.recent("runs", 1)
    assert json.loads(row["counters"])["notes"] == {"images": src.notes}


def dated(key, ts, text="text", source="calendar"):
    return Item(source, key, "event", key, text, ts)


def test_items_a_source_says_are_gone_are_forgotten_with_what_was_built_on_them(store):
    first = ListSource("calendar", [dated("stays", 150), dated("cancelled", 160),
                                    dated("old-holiday", 5)], cursor=None)
    run(store, {"calendar": first}, FakeModel(keep(topics=["Garden"]), keep(topics=["Garden"]),
                                              keep(topics=["Garden"])))
    ids = {i["source_key"]: i["id"] for i in store.kept_items()}
    store.save_kb_note("Topics/Garden.md", "topic", "Garden", "Mentions the cancelled thing.")
    store.save_kb_note("README.md", "index", "index", "A portrait that mentions it too.")
    store.add_card(title="Prepare", why="w", action_type="create_note", params={},
                   sources=[f"calendar:{ids['cancelled']}"], fingerprint="f1")
    store.add_card(title="Other", why="w", action_type="create_note", params={},
                   sources=[f"calendar:{ids['stays']}"], fingerprint="f2")
    second = ListSource("calendar", [dated("stays", 150)], cursor=None)
    second.gone = ["cancelled", "old-holiday", "never-stored"]     # any date
    result = run(store, {"calendar": second}, FakeModel())
    assert {i["source_key"] for i in store.kept_items()} == {"stays"}
    assert result.counters["calendar.forgotten"] == 2
    assert result.notes["calendar"] == ["2 item(s) that are gone (cancelled, or in a calendar "
                                        "you now skip) were removed from Hearth."]
    assert {c["title"] for c in store.list_cards("pending")} == {"Other"}
    assert store.kb_note("Topics/Garden.md")["overview"] is None      # written afresh
    assert store.kb_note("README.md")["overview"] is None


def test_a_short_read_forgets_nothing(store):
    """Only what the source says is gone is removed, never what a read didn't return."""
    run(store, {"calendar": ListSource("calendar", [dated("a", 150)], cursor=None)},
        FakeModel(keep()))
    run(store, {"calendar": ListSource("calendar", [], cursor=None)}, FakeModel())
    assert [i["source_key"] for i in store.kept_items()] == ["a"]
