import sqlite3
import stat
import time

import pytest

from hearth.store import SCHEMA_VERSION, Store


@pytest.fixture
def store():
    with Store() as s:
        yield s


def test_database_is_private(store):
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_reopen_keeps_schema(store):
    store.set_pointer("files", "42")
    store.close()
    with Store(store.path) as again:
        assert again.get_pointer("files") == "42"
        assert again.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_newer_schema_is_refused(store):
    store.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    store.close()
    with pytest.raises(RuntimeError, match="newer"):
        Store(store.path)


def test_pointer_upsert(store):
    assert store.get_pointer("imessage") is None
    store.set_pointer("imessage", "1")
    store.set_pointer("imessage", "2")
    assert store.get_pointer("imessage") == "2"


def test_kept_item_roundtrip(store):
    store.upsert_item(source="files", source_key="/a.md", content_hash="h1", verdict="keep",
                      title="Trip", summary="Planning Lisbon trip", topics=["Travel"],
                      people=["Sam"], ts=100.0)
    [item] = store.kept_items()
    assert item["summary"] == "Planning Lisbon trip"
    assert item["topics"] == ["Travel"] and item["people"] == ["Sam"]
    assert store.seen_hash("files", "/a.md") == "h1"


@pytest.mark.parametrize("verdict", ["junk", "sensitive"])
def test_non_kept_items_store_no_text(store, verdict):
    store.upsert_item(source="files", source_key="/b", content_hash="h", verdict=verdict,
                      title="secret title", summary="secret summary", topics=["x"], people=["y"])
    row = store.conn.execute("SELECT * FROM items").fetchone()
    assert row["title"] is None and row["summary"] is None
    assert row["topics"] == "[]" and row["people"] == "[]"
    assert store.kept_items() == []
    assert store.verdict_counts() == {verdict: 1}


def test_invalid_verdict_rejected(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_item(source="files", source_key="/c", content_hash="h", verdict="maybe")


def test_reprocessing_resets_kb_flag(store):
    store.upsert_item(source="files", source_key="/a", content_hash="h1", verdict="keep",
                      summary="v1")
    store.mark_in_kb([store.kept_items()[0]["id"]])
    assert store.kept_items(pending_kb=True) == []
    store.upsert_item(source="files", source_key="/a", content_hash="h2", verdict="keep",
                      summary="v2")
    assert [i["summary"] for i in store.kept_items(pending_kb=True)] == ["v2"]


def test_cards_dedupe_and_expire(store):
    kw = dict(title="Reply to Sam", why="Unanswered", action_type="draft_email",
              params={"to": "sam@example.com"}, sources=["imessage:1"], fingerprint="fp1")
    card_id = store.add_card(**kw)
    assert card_id is not None
    assert store.add_card(**kw) is None
    assert store.get_card(card_id)["params"] == {"to": "sam@example.com"}

    store.add_card(**{**kw, "fingerprint": "fp2", "expires_at": time.time() - 1})
    pending = store.list_cards()
    assert [c["id"] for c in pending] == [card_id]
    assert len(store.list_cards("expired")) == 1


def test_card_params_only_editable_while_pending(store):
    card_id = store.add_card(title="t", why="w", action_type="create_note", params={"a": 1},
                             sources=[], fingerprint="fp")
    store.update_card_params(card_id, {"a": 2})
    store.set_card_status(card_id, "done", "ok")
    store.update_card_params(card_id, {"a": 3})
    card = store.get_card(card_id)
    assert card["params"] == {"a": 2} and card["result"] == "ok"


def test_logs_and_runs(store):
    store.log_audit(None, "open_url", {"url": "https://x"}, "ok")
    store.log_egress("anthropic", "kb", 10, "[EMAIL] said hi", "abc")
    store.log_mcp("claude", "read_note", ["Travel.md"])
    run = store.start_run()
    store.finish_run(run, "ok", {"kept": 1})
    assert store.recent("audit")[0]["outcome"] == "ok"
    assert store.recent("egress")[0]["provider"] == "anthropic"
    assert store.recent("mcp_access")[0]["client"] == "claude"
    assert store.recent("runs")[0]["status"] == "ok"
    with pytest.raises(ValueError):
        store.recent("items")
