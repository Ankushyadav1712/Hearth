import json
import tomllib

import httpx
import pytest

from hearth import cli, config, kb, llm
from hearth.store import Store


class FakeWriterModel:
    """Local model stand-in: returns a deterministic overview naming the subject."""

    def __init__(self):
        self.calls = []

    def chat_json(self, system, user, schema, max_tokens=512):
        self.calls.append((system, user))
        first = user.splitlines()[0]
        if "portrait" in system:
            return json.dumps({"text": "The user is busy with travel and work."})
        return json.dumps({"text": f"Overview of {first.removeprefix('Subject: ')}."})


def add(store, key, title, summary, topics, people=(), ts=1_750_000_000):
    store.upsert_item(source="files", source_key=key, content_hash=key, verdict="keep",
                      title=title, summary=summary, topics=list(topics), people=list(people),
                      ts=ts)


@pytest.fixture
def cfg(hearth_home):
    c = config.parse(tomllib.loads(config.DEFAULT_CONFIG))
    c.profile.names = ["Ankush Yadav"]
    return c


@pytest.fixture
def store():
    with Store() as s:
        yield s


@pytest.fixture
def root(cfg):
    return cfg.kb_dir


def build(cfg, store, model=None, **kw):
    return kb.build(cfg, store, model or FakeWriterModel(), **kw)


def seed(store):
    add(store, "a", "Flights booked", "The user booked flights to Lisbon.", ["Lisbon Trip"],
        ["Sam"], ts=1_750_000_000)
    add(store, "b", "Hotel in Alfama", "The user reserved a hotel.", ["lisbon trips", "Travel"],
        ["Sam", "Ankush Yadav"], ts=1_750_100_000)
    add(store, "c", "Billing API", "Ship the billing API by Friday.", ["Work"], ["Maria"])
    add(store, "d", "Random thought", "The user wants a bike.", [])


# --- helpers --------------------------------------------------------------------------------

@pytest.mark.parametrize("a, b", [
    ("Lisbon Trip", "lisbon trips"),
    ("Job-Search", "job search"),
    ("Fitness", "FITNESS"),
])
def test_canonical_merges_variants(a, b):
    assert kb.canonical(a) == kb.canonical(b)


def test_name_index_fuzzy():
    idx = kb.NameIndex(["Home Renovation"])
    assert idx.resolve("home renovations") == "Home Renovation"
    assert idx.resolve("Home Renovaton") == "Home Renovation"
    assert idx.resolve("Garden") == "Garden"
    assert idx.resolve("!!!") == ""


def test_safe_filename():
    assert kb.safe_filename('A/B: "C"?') == "A B C"
    assert kb.safe_filename("..") == "Untitled"
    assert len(kb.safe_filename("x" * 200)) == 80


def test_inline_neutralises_markup():
    text = kb.inline("a\nb <!-- hearth:end --> [[Evil]]")
    assert "\n" not in text and "<!--" not in text and "-->" not in text and "[[" not in text


def test_merge_new_and_existing():
    new = kb.merge(None, "Work", "topic", "body v1")
    assert new.startswith("---\nhearth: managed\ntype: topic\n---\n# Work")
    assert "## My notes" in new
    edited = new.replace("## My notes\n\n", "## My notes\n\nmy own words\n") + "\nfooter\n"
    updated = kb.merge(edited, "Work", "topic", "body v2")
    assert "body v2" in updated and "body v1" not in updated
    assert "my own words" in updated and updated.endswith("footer\n")


def test_merge_respects_lock_and_removed_markers():
    new = kb.merge(None, "Work", "topic", "body")
    locked = new.replace("hearth: managed", "hearth: locked")
    assert kb.merge(locked, "Work", "topic", "x") is None
    assert kb.merge("# My own note\nno markers", "Work", "topic", "x") is None
    assert kb.merge(new.replace(kb.END, ""), "Work", "topic", "x") is None


def test_write_atomic_is_private(tmp_path):
    p = tmp_path / "sub" / "n.md"
    kb.write_atomic(p, "hello")
    assert p.read_text() == "hello" and oct(p.stat().st_mode & 0o777) == "0o600"
    assert list(p.parent.glob(".hearth-*")) == []


# --- building -------------------------------------------------------------------------------

def test_first_build_layout(cfg, store, root):
    seed(store)
    model = FakeWriterModel()
    result = build(cfg, store, model)

    assert sorted(result.written) == [
        "People/Maria.md", "People/Sam.md", "README.md",
        "Topics/Inbox.md", "Topics/Lisbon Trip.md", "Topics/Travel.md", "Topics/Work.md",
    ]
    lisbon = (root / "Topics/Lisbon Trip.md").read_text()
    assert "> Overview of Lisbon Trip." in lisbon
    assert "**People:** [[Sam]]" in lisbon
    assert "**Related:** [[Travel]]" in lisbon
    assert lisbon.index("Hotel in Alfama") < lisbon.index("Flights booked")  # newest first
    assert "from 2 item(s)" in lisbon
    assert "Ankush" not in lisbon  # the user's own name is never a person

    sam = (root / "People/Sam.md").read_text()
    assert "**Topics:** [[Lisbon Trip]], [[Travel]]" in sam

    inbox = (root / "Topics/Inbox.md").read_text()
    assert "Random thought" in inbox and "Overview" not in inbox

    readme = (root / "README.md").read_text()
    assert "> The user is busy with travel and work." in readme
    assert "- [[Lisbon Trip]]: 2 item(s)" in readme
    assert "- [[Sam]]: 2 mention(s)" in readme

    # 3 topic overviews (Inbox excluded) + 1 portrait
    assert len(model.calls) == 4
    assert store.kept_items(pending_kb=True) == []
    assert oct(root.stat().st_mode & 0o777) == "0o700"


def test_incremental_build_only_refreshes_dirty_topics(cfg, store, root):
    seed(store)
    build(cfg, store)
    model = FakeWriterModel()
    result = build(cfg, store, model)
    assert model.calls == [] and result.written == [] and result.overviews == 0

    add(store, "e", "Tickets", "Tram tickets bought.", ["Lisbon Trip"])
    model = FakeWriterModel()
    result = build(cfg, store, model)
    subjects = [u.splitlines()[0] for s, u in model.calls if "portrait" not in s]
    assert subjects == ["Subject: Lisbon Trip"]
    assert "Topics/Lisbon Trip.md" in result.written
    assert "Topics/Work.md" not in result.written


def test_user_edits_survive(cfg, store, root):
    seed(store)
    build(cfg, store)
    note = root / "Topics/Work.md"
    note.write_text(note.read_text().replace("## My notes\n\n", "## My notes\n\nAsk for a raise.\n"))
    add(store, "f", "Deploy", "Deployed the billing API.", ["Work"])
    build(cfg, store)
    text = note.read_text()
    assert "Ask for a raise." in text and "Deployed the billing API." in text


def test_locked_and_unmarked_notes_are_left_alone(cfg, store, root):
    seed(store)
    build(cfg, store)
    work = root / "Topics/Work.md"
    work.write_text(work.read_text().replace("hearth: managed", "hearth: locked"))
    frozen = work.read_text()
    travel = root / "Topics/Travel.md"
    travel.write_text("# Travel\nMy own note now.\n")
    add(store, "g", "More work", "More work happened.", ["Work", "Travel"])

    result = build(cfg, store)
    assert work.read_text() == frozen
    assert travel.read_text() == "# Travel\nMy own note now.\n"
    assert set(result.skipped_user_owned) == {"Topics/Work.md", "Topics/Travel.md"}


def test_deleted_notes_stay_deleted_until_restored(cfg, store, root):
    seed(store)
    build(cfg, store)
    (root / "People/Maria.md").unlink()
    add(store, "h", "Maria again", "Maria reviewed the PR.", ["Work"], ["Maria"])

    result = build(cfg, store)
    assert not (root / "People/Maria.md").exists()
    assert "People/Maria.md" in result.skipped_deleted
    assert "[[Maria]]" not in (root / "Topics/Work.md").read_text()
    assert store.kb_note("People/Maria.md")["deleted"] == 1

    build(cfg, store, restore=True)
    assert (root / "People/Maria.md").exists()
    assert store.kb_note("People/Maria.md")["deleted"] == 0


def test_user_created_note_with_same_name_is_not_overwritten(cfg, store, root):
    (root / "Topics").mkdir(parents=True)
    (root / "Topics/Work.md").write_text("mine")
    seed(store)
    result = build(cfg, store)
    assert (root / "Topics/Work.md").read_text() == "mine"
    assert "Topics/Work.md" in result.skipped_user_owned


def test_reclassified_item_disappears(cfg, store, root):
    seed(store)
    build(cfg, store)
    store.upsert_item(source="files", source_key="c", content_hash="c2", verdict="sensitive")
    build(cfg, store)
    work = (root / "Topics/Work.md").read_text()
    assert "Billing API" not in work and "No current items" in work


def test_person_topic_name_collision(cfg, store, root):
    add(store, "p", "Jordan trip", "The user visited Jordan with Jordan.", ["Jordan"], ["Jordan"])
    build(cfg, store)
    assert (root / "Topics/Jordan.md").exists()
    person = root / "People/Jordan (person).md"
    assert person.exists()
    assert "[[Jordan (person)|Jordan]]" in (root / "Topics/Jordan.md").read_text()


def test_rebuild_refreshes_all_overviews(cfg, store):
    seed(store)
    build(cfg, store)
    model = FakeWriterModel()
    result = build(cfg, store, model, rebuild=True)
    assert result.overviews == 3


def test_injection_in_summaries_is_neutralised(cfg, store, root):
    add(store, "x", "Evil <!-- hearth:end -->", "Text [[Passwords]] --> more", ["Work"])
    build(cfg, store)
    text = (root / "Topics/Work.md").read_text()
    assert text.count(kb.END) == 1 and "[[Passwords]]" not in text


def test_model_failure_keeps_items_pending(cfg, store):
    seed(store)

    class Down:
        def chat_json(self, *a, **k):
            raise llm.LocalLLMError("Ollama unreachable")

    with pytest.raises(llm.LocalLLMError):
        build(cfg, store, Down())
    assert len(store.kept_items(pending_kb=True)) == 4


# --- cloud writer ---------------------------------------------------------------------------

def test_cloud_writer_goes_through_guard(cfg, store, root):
    cfg.cloud.enabled = True
    cfg.cloud.tasks = ["kb"]
    add(store, "m", "Call Sam", "Call Sam on +1 415 555 0134.", ["Friends"], ["Sam"])
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "Cloud overview."}]})

    client = llm.AnthropicClient(cfg.cloud, httpx.Client(transport=httpx.MockTransport(handler)),
                                 "key")
    guard = llm.EgressGuard(cfg, store, client=client)
    kb.Builder(cfg, store, kb.CloudWriter(guard)).build()

    assert "> Cloud overview." in (root / "Topics/Friends.md").read_text()
    assert sent and all("415" not in json.dumps(body) for body in sent)
    assert {r["task"] for r in store.recent("egress")} == {"kb"}


def test_pick_writer(cfg, store):
    assert isinstance(kb.pick_writer(cfg, store, FakeWriterModel()), kb.LocalWriter)
    cfg.cloud.enabled = True
    assert isinstance(kb.pick_writer(cfg, store, FakeWriterModel()), kb.CloudWriter)
    cfg.cloud.tasks = ["cards"]
    assert isinstance(kb.pick_writer(cfg, store, FakeWriterModel()), kb.LocalWriter)


def test_text_from_plain_prose():
    assert kb._text_from("Just prose\nhere") == "Just prose here"
    assert kb._text_from('{"text": "ok"}') == "ok"
    assert kb._text_from("[1]") == ""


# --- store migration ------------------------------------------------------------------------

def test_v1_database_is_migrated(hearth_home):
    import sqlite3
    from hearth import store as store_mod

    path = hearth_home / ".hearth" / "state.db"
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.executescript(store_mod.SCHEMA_V1)
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    with Store(path) as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == store_mod.SCHEMA_VERSION
        s.save_kb_note("README.md", "index", "Hearth Knowledge", "portrait")
        assert s.kb_note("README.md")["overview"] == "portrait"


# --- CLI ------------------------------------------------------------------------------------

def test_cli_kb_build_and_status(hearth_home, monkeypatch, capsys):
    with Store() as s:
        seed(s)
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: FakeWriterModel())
    assert cli.main(["kb", "status"]) == 0
    assert "Pending:  4" in capsys.readouterr().out

    assert cli.main(["kb"]) == 0
    out = capsys.readouterr().out
    assert "4 item(s) → 8 note(s) written" in out

    (hearth_home / "Hearth Knowledge/People/Maria.md").unlink()
    assert cli.main(["kb", "build"]) == 0
    assert "Not recreated (you deleted them): 1" in capsys.readouterr().out

    assert cli.main(["kb", "status"]) == 0
    out = capsys.readouterr().out
    assert "Pending:  0" in out and "Deleted:  1" in out and "local (qwen3:4b)" in out


def test_cli_kb_reports_model_down(hearth_home, monkeypatch, capsys):
    with Store() as s:
        seed(s)

    class Down:
        def chat_json(self, *a, **k):
            raise llm.LocalLLMError("Ollama unreachable at x")

    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: Down())
    assert cli.main(["kb"]) == 1
    assert "Ollama unreachable" in capsys.readouterr().err


def test_cli_kb_open_without_kb(hearth_home, capsys):
    assert cli.main(["kb", "open"]) == 1


def test_rebuild_does_not_feed_old_overview(cfg, store):
    seed(store)
    build(cfg, store)
    model = FakeWriterModel()
    build(cfg, store, model, rebuild=True)
    prompts = [u for s, u in model.calls if "portrait" not in s]
    assert prompts and all("Previous overview: (none)" in u for u in prompts)

    add(store, "z", "More", "More Lisbon plans.", ["Lisbon Trip"])
    model = FakeWriterModel()
    build(cfg, store, model)
    [prompt] = [u for s, u in model.calls if "portrait" not in s]
    assert "Previous overview: Overview of Lisbon Trip." in prompt
