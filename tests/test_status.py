"""F1: every run leaves a record, the status document, `hearth status` and the doctor check."""

import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hearth import cli, config, doctor, pipeline, runlock, scheduler, status, store as store_mod
from hearth.llm import CloudError, EgressRefused, LocalLLMError
from hearth.sources.base import Batch
from hearth.store import Store
from test_kb import FakeWriterModel
from test_pipeline import ListSource, mk
from test_triage import FakeModel, keep

FIXTURES = sorted((Path(__file__).parent / "fixtures" / "status").glob("*.json"))
CANARY = "ZEBRA-CANARY-7731"


@pytest.fixture
def store():
    with Store() as s:
        yield s


@pytest.fixture
def cfg():
    return config.load()


def runs(store):
    return [dict(r) for r in store.conn.execute("SELECT * FROM runs ORDER BY id")]


def counters(row):
    return json.loads(row["counters"])


def full(store, cfg, model, sources_=None, **kw):
    kw.setdefault("steps", ("ingest",))
    src = sources_ if sources_ is not None else {"files": ListSource("files", [mk("a")])}
    orig = pipeline.ingest

    def ingest(*a, **k):
        return orig(*a, source_map=src, **k)
    pipeline.ingest, restore = ingest, orig
    try:
        return pipeline.full_run(cfg, store, model, origin=kw.pop("origin", "manual"), **kw)
    finally:
        pipeline.ingest = restore


# --- the database upgrade ------------------------------------------------------------------

def test_a_v3_database_upgrades_and_keeps_its_runs_and_cards(hearth_home):
    path = config.data_dir() / "state.db"
    config.ensure_private_dir(config.data_dir())
    conn = sqlite3.connect(path)
    for version in (1, 2, 3):
        conn.executescript(store_mod.MIGRATIONS[version])
    conn.execute("PRAGMA user_version=3")
    conn.execute("INSERT INTO runs (started_at, finished_at, status) VALUES (1, 2, 'ok')")
    conn.execute("INSERT INTO cards (created_at, title, why, action_type) "
                 "VALUES (1, 't', 'w', 'create_note')")
    conn.commit()
    conn.close()
    with Store() as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == store_mod.SCHEMA_VERSION
        [run] = runs(s)
        assert run["status"] == "ok" and run["origin"] == "" and run["pid"] is None
        assert s.conn.execute("SELECT claimed_at FROM cards").fetchone()[0] is None


# --- one row per run, whatever happens -----------------------------------------------------

def test_an_ok_run_leaves_one_row_with_its_summary(store, cfg):
    out = full(store, cfg, FakeModel(keep()))
    [row] = runs(store)
    assert out.status == "ok" and row["status"] == "ok" and row["origin"] == "manual"
    assert row["pid"] == os.getpid() and row["finished_at"]
    assert counters(row)["summary"] == out.lines and out.lines[0].startswith("Read 1 new")
    assert counters(row)["files.read"] == 1


def test_the_model_is_checked_before_reading_anything(store, cfg):
    read = []
    src = {"files": ListSource("files", [mk("a")])}
    src["files"].read = lambda cursor: read.append(cursor) or Batch([], None)
    out = full(store, cfg, FakeModel(keep()), src, precheck=lambda: "Ollama unreachable at x")
    [row] = runs(store)
    assert out.status == "model-down" and row["status"] == "model-down" and out.exit_code == 1
    assert read == [] and counters(row)["problems"] == {"model": "Ollama unreachable at x"}


def test_a_model_that_fails_mid_run_is_model_down(store, cfg):
    out = full(store, cfg, FakeModel(LocalLLMError("Ollama unreachable at x")))
    [row] = runs(store)
    assert row["status"] == "model-down" and out.exit_code == 1


@pytest.mark.parametrize("error, status_, reason", [
    (LocalLLMError("down"), "model-down", "the local model is unavailable"),
    (EgressRefused("refused"), "failed", "the cloud step was refused"),
    (CloudError("boom"), "failed", "the cloud model failed"),
])
def test_a_failing_knowledge_base_step_is_recorded(store, cfg, monkeypatch, error, status_,
                                                   reason):
    from hearth import kb

    def broken(*a, **k):
        raise error
    monkeypatch.setattr(kb, "build", broken)
    out = full(store, cfg, FakeModel(keep()), steps=("ingest", "kb", "cards"))
    [row] = runs(store)
    assert row["status"] == status_ and out.exit_code == 1
    assert counters(row)["problems"]["kb"] == reason
    assert "boom" not in json.dumps(counters(row)) and "refused" != counters(row)["problems"]["kb"]


def test_a_busy_run_lock_records_a_skip(store, cfg):
    with runlock.hold("nightly"):
        out = full(store, cfg, FakeModel(keep()), wait=0)
    [row] = runs(store)
    assert out.status == "skipped" and row["status"] == "skipped" and out.exit_code == 0
    assert "a run is already in progress (nightly" in counters(row)["reason"]


def test_a_run_in_another_process_blocks_this_one(store, cfg, tmp_path):
    ready = tmp_path / "ready"
    child = subprocess.Popen([sys.executable, "-c", (
        "import sys, time; from pathlib import Path; from hearth import runlock\n"
        "with runlock.hold('nightly'):\n"
        f"    Path({str(ready)!r}).write_text('x'); time.sleep(30)\n")])
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.05)
        assert runlock.holder()["origin"] == "nightly"
        assert full(store, cfg, FakeModel(keep()), wait=0).status == "skipped"
    finally:
        child.send_signal(signal.SIGKILL)       # never abort(): that pops a crash dialog
        child.wait()
    assert runlock.holder() is None             # the lock went with the process


def test_a_run_whose_process_died_shows_as_interrupted(store, cfg):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    store.start_run(origin="nightly", pid=dead.pid)
    old = store.start_run()                      # a crashed run from before F1 (no pid)
    assert status.snapshot(cfg, store)["run"]["interrupted"] == 2
    full(store, cfg, FakeModel(keep()))
    statuses = {r["id"]: r["status"] for r in runs(store)}
    assert statuses[old] == "interrupted" and list(statuses.values()).count("interrupted") == 2
    assert status.snapshot(cfg, store)["run"]["interrupted"] == 0


def test_a_scheduled_run_on_battery_records_a_skip(hearth_home, monkeypatch, capsys):
    monkeypatch.setattr(scheduler, "power_state", lambda *a: scheduler.Power(False, "on battery"))
    assert cli.main(["run", "--scheduled"]) == 0
    with Store() as s:
        [row] = runs(s)
    assert row["status"] == "skipped" and row["origin"] == "nightly"
    assert counters(row)["reason"] == "on battery"
    assert json.loads(status.status_path().read_text())["run"]["last"]["status"] == "skipped"


def test_the_dashboard_refuses_to_run_while_another_run_holds_the_lock(cfg, hearth_home):
    from fastapi.testclient import TestClient

    from hearth.web import app as web
    client = TestClient(web.create_app(cfg, "t" * 32, model_factory=FakeWriterModel))
    client.headers["x-hearth-token"] = "t" * 32
    with runlock.hold("manual"):
        refused = client.post("/api/run")
    assert refused.status_code == 409 and "manual" in refused.json()["error"]


def test_the_status_step_follows_the_run(store, cfg):
    seen = []
    full(store, cfg, FakeModel(keep()), steps=("ingest", "kb"),
         step=lambda name: seen.append((name, runlock.holder()["step"])))
    assert seen == [("reading and triaging", "reading and triaging"),
                    ("updating the knowledge base", "updating the knowledge base")]


# --- the status document -------------------------------------------------------------------

def test_the_snapshot_has_the_published_shape(store, cfg):
    full(store, cfg, FakeModel(keep()))
    snap = status.snapshot(cfg, store)
    assert snap["schema"] == 1 and snap["cards"] == []
    assert set(snap) == {"schema", "generated_at", "hearth_version", "app_source", "kb",
                         "hotkey", "schedule", "run", "attention", "counts", "cards", "claimed"}
    assert snap["hotkey"] is None           # no key is set until someone asks for one
    assert set(snap["run"]) == {"active", "last", "last_success_at", "last_nightly",
                                "nightly_base_at", "interrupted", "interrupted_at"}
    assert snap["run"]["last"]["origin"] == "manual" and snap["counts"]["kept"] == 1
    assert snap["kb"] == {"path": str(cfg.kb_dir), "exists": False, "protected": False}


def test_the_key_reaches_the_app_as_the_app_needs_it(store, cfg):
    """The app registers what status.json says, and checks it again against its own table."""
    cfg.sidekick.key = "cmd-shift-space"
    snap = status.snapshot(cfg, store)
    assert snap["hotkey"] == {"keycode": 49, "modifiers": 768, "text": "\u21e7\u2318Space"}


def test_a_key_that_cannot_be_used_reaches_the_app_as_no_key(store, cfg):
    """Rather than a combination the app would have to refuse. `hearth doctor` says what is
    wrong with it; the app simply registers nothing."""
    cfg.sidekick.key = "cmd-c"
    assert status.snapshot(cfg, store)["hotkey"] is None


def test_source_problems_come_only_from_the_nightly_job(store, cfg, monkeypatch):
    blocked = ListSource("notes", [], error=__import__("hearth").sources.SourceUnavailable(
        "needs Full Disk Access"))
    full(store, cfg, FakeModel(keep()), {"notes": blocked})              # a terminal run
    snap = status.snapshot(cfg, store)
    assert not [w for w in snap["attention"] if w["id"].startswith("source:")]
    full(store, cfg, FakeModel(keep()), {"notes": blocked}, origin="nightly")
    [warning] = [w for w in status.snapshot(cfg, store)["attention"]
                 if w["id"].startswith("source:")]
    assert warning["id"] == "source:notes" and "Full Disk Access" in warning["text"]


def test_nothing_personal_ever_reaches_the_status(store, cfg, capsys, hearth_home, monkeypatch):
    """A distinctive string planted in an item, a note overview and an egress preview never
    appears in status.json or `hearth status`. Waiting cards are published on purpose (the menu
    bar shows and confirms them), in the private file only, never in the terminal summary."""
    store.upsert_item(source="files", source_key="k", content_hash="h", verdict="keep",
                      title=f"Title {CANARY}", summary=f"Summary {CANARY}", topics=["Work"])
    store.save_kb_note("Topics/Work.md", "topic", "Work", f"Overview {CANARY}")
    store.log_egress("anthropic", "kb", 10, f"preview {CANARY}", "0" * 64)
    store.add_card(title="Card CARDMARK", why="because", action_type="create_note",
                   params={"title": "Note", "body": "Body"}, sources=["files:1"],
                   fingerprint="f")
    status.publish(cfg, store)
    monkeypatch.setattr(scheduler, "status", lambda *a, **k: {"installed": False})
    cli.main(["status"])
    text = capsys.readouterr().out
    cli.main(["status", "--json"])
    doc = capsys.readouterr().out
    assert CANARY not in status.status_path().read_text() and CANARY not in text + doc
    assert "CARDMARK" in status.status_path().read_text() and "CARDMARK" not in text


def test_the_status_file_is_private_and_replaced_atomically(store, cfg, tmp_path):
    folder = status.status_dir()
    config.ensure_private_dir(config.data_dir())
    config.ensure_private_dir(folder)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("keep me")
    status.status_path().symlink_to(elsewhere)             # planted: replaced, not followed
    status.write(status.snapshot(cfg, store))
    assert elsewhere.read_text() == "keep me"
    assert not status.status_path().is_symlink()
    assert stat.S_IMODE(status.status_path().stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_writers_take_turns_and_a_failed_write_leaves_nothing(store, cfg, monkeypatch):
    snap = status.snapshot(cfg, store)
    threads = [threading.Thread(target=status.write, args=({**snap, "n": i},))
               for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert json.loads(status.status_path().read_text())["schema"] == 1
    before = status.status_path().read_text()

    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(status.json, "dump", broken)
    with pytest.raises(OSError):
        status.write(snap)
    assert status.status_path().read_text() == before
    assert not list(status.status_dir().glob(".status.*"))


def test_refresh_never_raises(cfg, monkeypatch, capsys):
    monkeypatch.setattr(status, "snapshot", lambda *a, **k: 1 / 0)
    status.refresh(cfg)
    assert "status not updated: ZeroDivisionError" in capsys.readouterr().err


# --- the warning rules (shared with the menu-bar app) --------------------------------------

@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_warning_rules(path):
    case = json.loads(path.read_text())
    live = case["live"]
    got = status.assess(case["snapshot"], live["job_loaded"], live["now"], live["woke_at"],
                        live["log_mtime"])
    assert [w["id"] for w in got] == case["expect"]
    assert all(set(w) >= {"id", "level", "text", "fix"} for w in got)


def test_there_are_fixtures_for_every_rule():
    ids = {i for p in FIXTURES for i in json.loads(p.read_text())["expect"]}
    assert ids >= {"job-not-loaded", "job-off", "overdue", "nightly-missing", "nightly-crashed",
                   "interrupted", "model-down", "card-stuck"}


def test_a_card_that_never_finished_is_pointed_out(store, cfg):
    from hearth import cards

    assert status.STUCK_AFTER == cards.STUCK_AFTER
    card_id = store.add_card(title="Secret title", why="w", action_type="create_note",
                             params={"title": "N", "body": "B"}, sources=[], fingerprint="f")
    assert store.claim_card(card_id)
    snap = status.snapshot(cfg, store)
    [claimed] = snap["claimed"]
    assert claimed["id"] == card_id and set(claimed) == {"id", "claimed_at"}
    assert "Secret title" not in json.dumps(snap["claimed"])
    fresh = status.assess(snap, True, claimed["claimed_at"] + 60)
    assert "card-stuck" not in [w["id"] for w in fresh]
    [stuck] = [w for w in status.assess(snap, True, claimed["claimed_at"] + 601)
               if w["id"] == "card-stuck"]
    assert stuck["text"] == (f"Card {card_id} started running over 10 minutes ago and never "
                             "finished.")
    assert stuck["fix"].endswith(f"`hearth cards dismiss {card_id}`.")


# --- `hearth status` and `hearth doctor` ---------------------------------------------------

def live_status(installed=True, loaded=True):
    return lambda *a, **k: {"installed": installed, "loaded": loaded}


def test_hearth_status_prints_counts_and_warnings(hearth_home, monkeypatch, capsys):
    monkeypatch.setattr(scheduler, "status", live_status(loaded=False))
    monkeypatch.setattr(status, "_schedule", lambda cfg: {
        "installed": True, "plist_mtime": time.time(), "hour": 3, "minute": 0,
        "require_ac_power": True})
    assert cli.main(["status"]) == 1                      # an error-level warning
    out = capsys.readouterr().out
    assert "Nightly run: 03:00, NOT loaded" in out and "installed but not loaded" in out
    assert "Waiting cards: 0" in out

    monkeypatch.setattr(scheduler, "status", live_status(loaded=True))
    assert cli.main(["status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["live"] == {"job_loaded": True} and doc["schema"] == 1
    assert [w["id"] for w in doc["attention"]] == ["overdue"]   # nothing has run yet


@pytest.mark.parametrize("live, run_ago, level, words", [
    ({"installed": False}, None, doctor.WARN, "not scheduled"),
    ({"installed": True, "loaded": False}, None, doctor.FAIL, "not loaded"),
    ({"installed": True, "loaded": True}, 3600, doctor.OK, "last successful run 1 h ago"),
    ({"installed": True, "loaded": True}, 30 * 3600, doctor.WARN, "30 h ago"),
    ({"installed": True, "loaded": True}, None, doctor.WARN, "no successful run yet"),
])
def test_doctor_nightly_check(store, cfg, live, run_ago, level, words):
    now = time.time()
    if run_ago is not None:
        run_id = store.start_run(origin="nightly")
        store.finish_run(run_id, "ok", {})
        store.conn.execute("UPDATE runs SET finished_at=?", (now - run_ago,))
    check = doctor.check_nightly(cfg, store, live=live, now=now)
    assert check.status == level and words in check.detail


# --- from the review -----------------------------------------------------------------------

def published():
    return json.loads(status.status_path().read_text())


def test_after_a_run_the_status_file_shows_no_run_going(store, cfg):
    full(store, cfg, FakeModel(keep()), steps=("ingest", "kb"))
    assert published()["run"]["active"] is None
    assert published()["run"]["last"]["status"] == "ok"


def test_after_a_dashboard_run_the_status_file_shows_no_run_going(cfg, hearth_home):
    from fastapi.testclient import TestClient

    from hearth.web import app as web
    client = TestClient(web.create_app(cfg, "t" * 32, model_factory=FakeWriterModel))
    client.headers["x-hearth-token"] = "t" * 32
    assert client.post("/api/run", params={"steps": "kb"}).json()["ok"]
    for _ in range(200):
        if not client.get("/api/state").json()["run"]["running"]:
            break
        time.sleep(0.05)
    assert published()["run"]["active"] is None


def test_a_skip_recorded_during_a_run_is_not_the_last_run(store, cfg):
    first = store.start_run(origin="dashboard", pid=os.getpid())
    store.record_run("nightly", "skipped", {"reason": "a run is already in progress"})
    time.sleep(0.01)
    store.finish_run(first, "model-down", {"problems": {"model": "Ollama unreachable at x"}})
    snap = status.snapshot(cfg, store)
    assert snap["run"]["last"]["status"] == "model-down"
    assert [w["id"] for w in snap["attention"]] == ["model-down"]


def test_a_skipped_night_does_not_hide_what_the_last_real_run_found(store, cfg):
    blocked = ListSource("notes", [], error=__import__("hearth").sources.SourceUnavailable(
        "needs Full Disk Access"))
    full(store, cfg, FakeModel(keep()), {"notes": blocked}, origin="nightly",
         precheck=lambda: None)
    store.record_run("nightly", "skipped", {"reason": "on battery"})
    ids = [w["id"] for w in status.snapshot(cfg, store)["attention"]]
    assert ids == ["source:notes"]
    full(store, cfg, FakeModel(keep()), origin="nightly", precheck=lambda: "Ollama unreachable")
    store.record_run("nightly", "skipped", {"reason": "on battery"})
    assert "model-down" in [w["id"] for w in status.snapshot(cfg, store)["attention"]]


class StopsOnSecond(FakeModel):
    def __init__(self, error):
        super().__init__(keep())
        self.error = error

    def chat_json(self, *a, **k):
        if len(self.calls) >= 1:
            raise self.error
        return super().chat_json(*a, **k)


@pytest.mark.parametrize("error, status_", [(KeyboardInterrupt(), "stopped"),
                                            (RuntimeError("boom"), "failed")])
def test_a_run_stopped_mid_ingest_keeps_its_counts_and_problems(store, cfg, error, status_):
    blocked = ListSource("notes", [], error=__import__("hearth").sources.SourceUnavailable(
        "needs Full Disk Access"))
    src = {"notes": blocked, "files": ListSource("files", [mk("a"), mk("b"), mk("c")])}
    with pytest.raises(type(error)):
        full(store, cfg, StopsOnSecond(error), src)
    [row] = runs(store)
    c = counters(row)
    assert row["status"] == status_ and c["files.read"] == 3 and c["processed"] == 1
    assert "notes" in c["problems"]
    if status_ == "failed":
        assert c["problems"]["run"] == "an unexpected error (RuntimeError)"
        assert "boom" not in json.dumps(c)


def test_hearth_ingest_is_labelled_as_itself(hearth_home, monkeypatch):
    from hearth import sources as sources_mod
    seen = {}

    class Watching(ListSource):
        def read(self, cursor):
            seen["holder"] = runlock.holder()
            return super().read(cursor)
    monkeypatch.setattr(sources_mod, "build", lambda cfg: {"files": Watching("files", [])})
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: FakeModel(keep()))
    assert cli.main(["ingest"]) == 0
    assert seen["holder"]["origin"] == "ingest" and seen["holder"]["step"] == "reading and triaging"


def v3_database(rows=()):
    path = config.data_dir() / "state.db"
    config.ensure_private_dir(config.data_dir())
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    for version in (1, 2, 3):
        conn.executescript(store_mod.MIGRATIONS[version])
    conn.execute("PRAGMA user_version=3")
    for started, finished, status_ in rows:
        conn.execute("INSERT INTO runs (started_at, finished_at, status) VALUES (?, ?, ?)",
                     (started, finished, status_))
    conn.commit()
    conn.close()
    return path


def test_the_upgrade_closes_runs_left_running_by_older_versions(hearth_home, cfg):
    v3_database([(1, None, "running"), (2, 3, "ok")])
    with Store() as s:
        assert [r["status"] for r in runs(s)] == ["interrupted", "ok"]
        assert status.snapshot(cfg, s)["run"]["interrupted"] == 0


def test_an_interrupted_upgrade_changes_nothing_and_the_next_one_works(hearth_home, monkeypatch):
    path = v3_database([(1, None, "running")])
    real = Store._add_columns

    def half(self, wanted):
        real(self, wanted[:1])
        raise sqlite3.OperationalError("power cut")
    monkeypatch.setattr(Store, "_add_columns", half)
    with pytest.raises(sqlite3.OperationalError):
        Store()
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert "origin" not in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    conn.close()
    monkeypatch.setattr(Store, "_add_columns", real)
    with Store() as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == store_mod.SCHEMA_VERSION


def test_many_processes_opening_an_old_database_at_once_all_succeed(hearth_home):
    v3_database()
    code = "from hearth.store import Store\nwith Store() as s: pass\n"
    procs = [subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.PIPE)
             for _ in range(5)]
    results = [(p.wait(), p.stderr.read().decode()) for p in procs]
    assert all(rc == 0 for rc, _ in results), results
    with Store() as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == store_mod.SCHEMA_VERSION


@pytest.mark.parametrize("damage", ["newer", "garbage"])
def test_doctor_reports_a_database_it_cannot_read_instead_of_crashing(hearth_home, cfg, damage):
    path = config.db_path()
    config.ensure_private_dir(path.parent)
    if damage == "newer":                          # a future Hearth's database
        v3_database()
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA user_version=99")
        conn.commit()
        conn.close()
    else:
        path.write_bytes(os.urandom(4096))
    check = doctor.check_nightly(cfg, live={"installed": True, "loaded": True})
    if damage == "garbage":
        assert check.status == doctor.FAIL and "can't be read" in check.detail
    else:
        assert check.status == doctor.WARN        # readable: just no runs recorded
        conn = sqlite3.connect(path)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 99   # never upgraded
        conn.close()


def test_hearth_run_shows_the_cause_and_prints_as_it_goes(hearth_home, monkeypatch, capsys):
    from hearth import kb

    order = []

    def broken(*a, **k):
        order.append(capsys.readouterr().out)     # what was printed before this step
        raise CloudError("anthropic: HTTP 401")
    monkeypatch.setattr(kb, "build", broken)
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: FakeModel(keep()))
    docs = hearth_home / "Documents"
    docs.mkdir()
    (docs / "note.md").write_text("A document with enough text to be worth keeping.")
    assert cli.main(["run"]) == 1
    assert "Read 1 new item(s)" in order[0]        # printed before the next step began
    err = capsys.readouterr().err
    assert "stopped: the cloud model failed" in err and "anthropic: HTTP 401" in err


# --- from the verification round ----------------------------------------------------------

def test_hearth_status_publishes_under_the_status_lock(hearth_home, monkeypatch):
    """It snapshots while holding status.lock (publish), never writes a view taken before."""
    monkeypatch.setattr(scheduler, "status", lambda *a, **k: {"installed": False})

    def old_way(*a, **k):
        raise AssertionError("write() of a snapshot taken outside the lock")
    monkeypatch.setattr(status, "write", old_way)
    assert cli.main(["status"]) == 0
    assert published()["run"]["active"] is None


def test_a_terminal_that_goes_away_does_not_stop_the_run(store, cfg):
    def gone(line):
        raise BrokenPipeError(32, "Broken pipe")
    out = full(store, cfg, FakeModel(keep()), steps=("ingest", "kb"), on_line=gone)
    [row] = runs(store)
    assert out.status == "ok" and row["status"] == "ok" and out.notes_written is not None


def test_a_crash_is_the_reason_not_a_source_problem(store, cfg):
    blocked = ListSource("notes", [], error=__import__("hearth").sources.SourceUnavailable(
        "needs Full Disk Access"))
    src = {"notes": blocked, "files": ListSource("files", [mk("a"), mk("b")])}
    with pytest.raises(RuntimeError):
        full(store, cfg, StopsOnSecond(RuntimeError("boom")), src, origin="nightly")
    last = status.snapshot(cfg, store)["run"]["last"]
    assert last["reason"] == "an unexpected error (RuntimeError)"


def test_a_model_down_mid_run_gives_that_as_the_reason(store, cfg):
    full(store, cfg, FakeModel(LocalLLMError("Ollama unreachable at x")))
    assert status.snapshot(cfg, store)["run"]["last"]["reason"] == "the local model is unavailable"


def test_an_interrupted_run_stays_news_after_a_skip_and_hides_nothing(store, cfg):
    full(store, cfg, FakeModel(keep()), origin="nightly", precheck=lambda: "Ollama unreachable")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    store.start_run(origin="nightly", pid=dead.pid)            # killed mid-run
    store.record_run("nightly", "skipped", {"reason": "on battery"})
    snap = status.snapshot(cfg, store)
    ids = [w["id"] for w in status.assess(snap, True, time.time())]
    assert "interrupted" in ids and "model-down" in ids
    full(store, cfg, FakeModel(keep()), origin="nightly")      # a run gets through
    snap = status.snapshot(cfg, store)
    assert snap["run"]["interrupted"] == 0
    assert "model-down" not in [w["id"] for w in snap["attention"]]


def test_doctor_survives_odd_data_and_status_explains_a_broken_database(hearth_home, cfg,
                                                                        capsys):
    with Store() as s:
        run_id = s.start_run(origin="nightly")
        s.finish_run(run_id, "ok", {})
        s.conn.execute("UPDATE runs SET finished_at='yesterday'")
        s.conn.commit()
    check = doctor.check_nightly(cfg, live={"installed": True, "loaded": True})
    assert check.status == doctor.WARN
    config.db_path().write_bytes(os.urandom(4096))
    assert cli.main(["status"]) == 1
    assert "can't be read" in capsys.readouterr().err
