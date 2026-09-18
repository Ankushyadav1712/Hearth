import json
import tomllib

import pytest

from hearth import cli, config, kb, regroup, topics, triage
from hearth.store import Store
from test_kb import FakeWriterModel


class FakeGrouper(FakeWriterModel):
    """Answers the two regroup prompts; falls back to overview writing for kb builds."""

    def __init__(self, themes, assignments):
        super().__init__()
        self.themes = themes
        self.assignments = assignments

    def chat_json(self, system, user, schema, max_tokens=512):
        props = schema.get("properties", {})
        if "themes" in props:
            self.calls.append(("themes", user))
            return json.dumps({"themes": self.themes})
        if "assignments" in props:
            self.calls.append(("assign", user))
            batch = [line[2:] for line in user.splitlines() if line.startswith("- ")]
            rows = [{"topic": t, "theme": self.assignments[t]} for t in batch
                    if t in self.assignments]
            return json.dumps({"assignments": rows})
        return super().chat_json(system, user, schema, max_tokens)


def add(store, key, topics_, ts=1_750_000_000):
    store.upsert_item(source="files", source_key=key, content_hash=key, verdict="keep",
                      title=f"Item {key}", summary=f"Summary {key}.", topics=topics_,
                      people=[], ts=ts)


@pytest.fixture
def cfg(hearth_home):
    config.write_default()
    return config.parse(tomllib.loads(config.DEFAULT_CONFIG))


@pytest.fixture
def store():
    with Store() as s:
        yield s


def seed(store):
    add(store, "a", ["Interview Prep"])
    add(store, "b", ["Offer Letter Review"])
    add(store, "c", ["Resume Update"])
    add(store, "d", ["Resume Update"])
    add(store, "e", ["Lisbon Trip"])
    add(store, "f", ["Flight Booking"])
    add(store, "g", ["Random Thought"])


THEMES = ["Job Search", "Travel", "Misc", "Other"]
ASSIGN = {"Interview Prep": "Job Search", "Offer Letter Review": "Job Search",
          "Resume Update": "Job Search", "Lisbon Trip": "Travel", "Flight Booking": "Travel",
          "Random Thought": "Other"}


def grouper():
    return FakeGrouper(THEMES, ASSIGN)


# --- proposing ------------------------------------------------------------------------------

def test_propose_groups_topics(store):
    seed(store)
    p = regroup.propose(store, grouper())
    assert p.themes == ["Job Search", "Travel"]           # vague "Misc"/"Other" dropped
    assert p.mapping == {
        "Resume Update": "Job Search", "Interview Prep": "Job Search",
        "Offer Letter Review": "Job Search", "Lisbon Trip": "Travel",
        "Flight Booking": "Travel", "Random Thought": kb.INBOX,
    }
    assert (p.before, p.after) == (6, 3)
    assert p.counts["Resume Update"] == 2


def test_propose_ignores_invalid_assignments(store):
    seed(store)
    bad = FakeGrouper(["Job Search", "Travel"],
                      {"Interview Prep": "Invented Theme", "Resume Update": "Job Search"})
    p = regroup.propose(store, bad)
    assert p.mapping["Interview Prep"] == kb.INBOX         # invalid theme → treated as unplaced
    assert p.mapping["Resume Update"] == "Job Search"


def test_propose_needs_topics_and_themes(store):
    add(store, "a", ["Only One"])
    with pytest.raises(regroup.RegroupError, match="fewer than two"):
        regroup.propose(store, grouper())
    seed(store)
    with pytest.raises(regroup.RegroupError, match="usable themes"):
        regroup.propose(store, FakeGrouper(["Misc"], {}))


def test_propose_batches_assignments(store, monkeypatch):
    monkeypatch.setattr(regroup, "BATCH", 2)
    seed(store)
    model = grouper()
    regroup.propose(store, model)
    assert sum(kind == "assign" for kind, _ in model.calls) == 3


def test_save_and_load(store):
    seed(store)
    p = regroup.propose(store, grouper())
    path = regroup.save(p)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    loaded = regroup.load()
    assert loaded.mapping == p.mapping and loaded.after == p.after


def test_load_missing_or_corrupt(hearth_home):
    config.write_default()
    assert regroup.load() is None
    regroup.proposal_path().write_text("{nope")
    assert regroup.load() is None


def test_describe(store):
    seed(store)
    lines = regroup.describe(regroup.propose(store, grouper()))
    assert lines[0].startswith("Job Search  (3 topics, 4 items)")
    assert "Resume Update" in lines[0]


# --- applying -------------------------------------------------------------------------------

def test_apply_merges_archives_and_keeps_edits(cfg, store):
    seed(store)
    kb.build(cfg, store, FakeWriterModel())
    root = cfg.kb_dir
    edited = root / "Topics/Interview Prep.md"
    edited.write_text(edited.read_text().replace("## My notes\n\n", "## My notes\n\nAsk about salary.\n"))

    p = regroup.propose(store, grouper())
    done = regroup.apply(cfg, store, p, grouper())

    job = (root / "Topics/Job Search.md").read_text()
    assert "Item a" in job and "Item c" in job and "from 4 item(s)" in job
    assert (root / "Topics/Travel.md").exists()
    assert "Item g" in (root / "Topics/Inbox.md").read_text()

    assert (root / ".archive/Topics/Resume Update.md").exists()
    assert not (root / "Topics/Resume Update.md").exists()
    assert "Topics/Interview Prep.md" in done["kept_with_link"]
    kept = edited.read_text()
    assert "Ask about salary." in kept and "Merged into [[Job Search]]" in kept

    # Items themselves are never rewritten.
    assert {tuple(i["topics"]) for i in store.kept_items()} >= {("Interview Prep",)}
    assert topics.counts(store)["Job Search"] == 4


def test_apply_is_undone_by_reset(cfg, store):
    seed(store)
    kb.build(cfg, store, FakeWriterModel())
    regroup.apply(cfg, store, regroup.propose(store, grouper()), grouper())
    done = regroup.reset(cfg, store, FakeWriterModel())
    root = cfg.kb_dir
    assert store.topic_aliases() == {}
    assert "Topics/Resume Update.md" in done["restored"]
    assert "Item c" in (root / "Topics/Resume Update.md").read_text()
    assert topics.counts(store)["Resume Update"] == 2


def test_untouched_detection():
    fresh = kb.merge(None, "Work", "topic", "body")
    assert regroup._untouched(fresh, "Work", "topic")
    assert not regroup._untouched(fresh + "my line\n", "Work", "topic")
    assert not regroup._untouched(fresh.replace("managed", "locked"), "Work", "topic")
    assert not regroup._untouched("# Work\nno markers", "Work", "topic")


# --- triage reuses existing topics ------------------------------------------------------------

def test_prompt_lists_existing_topics():
    from hearth.sources.base import Item

    item = Item("files", "k", "file", "t", "text", 0)
    assert "Existing topics (reuse one if it fits): Job Search, Travel" in \
        triage.user_prompt(item, ["Job Search", "Travel"])
    assert "Existing topics" not in triage.user_prompt(item)
    assert "REUSE one of them" in triage.SYSTEM


def test_ingest_offers_known_topics(cfg, store):
    from hearth import pipeline
    from test_pipeline import FakeModel, ListSource, keep, mk

    seed(store)
    store.set_topic_aliases({kb.canonical("Resume Update"): "Job Search"})
    model = FakeModel(keep(topics=["New Area"]), keep())
    pipeline.ingest(cfg, store, model,
                    source_map={"files": ListSource("files", [mk("x"), mk("y")])})
    assert "Existing topics (reuse one if it fits): Job Search" in model.calls[0]
    assert "Resume Update" not in model.calls[0]          # merged names aren't offered
    assert "New Area" in model.calls[1]                   # new topics join the list


# --- CLI ------------------------------------------------------------------------------------

def test_cli_topics_and_regroup_flow(hearth_home, capsys, monkeypatch):
    config.write_default()
    with Store() as s:
        seed(s)
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: grouper())
    assert cli.main(["kb"]) == 0
    capsys.readouterr()

    assert cli.main(["kb", "topics"]) == 0
    out = capsys.readouterr().out
    assert "6 topic(s) for 7 kept item(s); 5 have only one item" in out
    assert "hearth kb regroup" in out

    assert cli.main(["kb", "regroup"]) == 0
    out = capsys.readouterr().out
    assert "Proposal: 6 topics → 3" in out and "Nothing has changed yet" in out
    with Store() as s:
        assert s.topic_aliases() == {}

    assert cli.main(["kb", "regroup", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "Applied: 6 topic(s) merged into 3 (6 before)" in out
    assert "--reset" in out

    assert cli.main(["kb", "topics"]) == 0
    assert "3 topic(s)" in capsys.readouterr().out

    assert cli.main(["kb", "regroup", "--reset"]) == 0
    assert "merge(s) removed" in capsys.readouterr().out


def test_cli_apply_without_proposal(hearth_home, capsys, monkeypatch):
    config.write_default()
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: grouper())
    assert cli.main(["kb", "regroup", "--apply"]) == 1
    assert "No proposal yet" in capsys.readouterr().err


def test_cli_show_saved_proposal(hearth_home, capsys, monkeypatch):
    config.write_default()
    with Store() as s:
        seed(s)
    model = grouper()
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: model)
    assert cli.main(["kb", "regroup", "--show"]) == 1
    assert "No proposal yet" in capsys.readouterr().err
    cli.main(["kb", "regroup"])
    calls = len(model.calls)
    capsys.readouterr()
    assert cli.main(["kb", "regroup", "--show"]) == 0
    assert "Job Search  (3 topics, 4 items)" in capsys.readouterr().out
    assert len(model.calls) == calls                      # no new model call


def test_truncated_theme_list_is_salvaged(store):
    """Real failure: the model listed ~80 themes and was cut off mid-string."""
    seed(store)

    class Truncated(FakeGrouper):
        def chat_json(self, system, user, schema, max_tokens=512):
            if "themes" in schema.get("properties", {}):
                return '{"themes": [\n  "Job Search",\n  "Travel",\n  "Financial Educ'
            return super().chat_json(system, user, schema, max_tokens)

    p = regroup.propose(store, Truncated([], ASSIGN))
    assert p.themes == ["Job Search", "Travel"]


def test_theme_step_sees_only_the_biggest_topics(store, monkeypatch):
    monkeypatch.setattr(regroup, "THEME_INPUT", 2)
    seed(store)
    model = grouper()
    regroup.propose(store, model)
    themes_prompt = next(u for kind, u in model.calls if kind == "themes")
    assert themes_prompt.count("\n- ") == 2 and "Resume Update (2)" in themes_prompt
    assert "(the 2 largest)" in themes_prompt


def test_theme_schema_caps_the_list():
    arr = regroup.THEMES_SCHEMA["properties"]["themes"]
    assert arr["maxItems"] == regroup.MAX_THEMES and arr["minItems"] == regroup.MIN_THEMES
