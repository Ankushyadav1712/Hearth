import time
import tomllib

import pytest
from fastapi.testclient import TestClient

from hearth import config, kb
from hearth.llm import LocalLLMError
from hearth.store import Store
from hearth.web import app as web
from test_kb import FakeWriterModel

TOKEN = "test-token"


@pytest.fixture
def cfg(hearth_home):
    config.write_default()
    return config.parse(tomllib.loads(config.DEFAULT_CONFIG))


@pytest.fixture
def store():
    with Store() as s:
        yield s


@pytest.fixture
def client(cfg):
    return TestClient(web.create_app(cfg, TOKEN, model_factory=FakeWriterModel))


def auth(client):
    client.headers.update({"x-hearth-token": TOKEN})
    return client


def seed_items(store, n=2):
    for i in range(n):
        store.upsert_item(source="files", source_key=f"k{i}", content_hash=f"h{i}", verdict="keep",
                          title=f"Item {i}", summary=f"Summary {i}", topics=["Work"],
                          people=["Sam"], ts=time.time())
    store.upsert_item(source="files", source_key="s", content_hash="hs", verdict="sensitive")


def seed_card(store, action_type="create_note", params=None, fp="fp1"):
    return store.add_card(title="Save checklist", why="Trip is close", action_type=action_type,
                          params=params or {"title": "Checklist", "body": "- pack"},
                          sources=["files:1"], fingerprint=fp)


# --- auth -----------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/api/state", "/api/cards", "/api/notes", "/api/items",
                                  "/api/logs/audit", "/api/note?path=README.md"])
def test_api_requires_token(client, path):
    assert client.get(path).status_code == 401


def test_mutations_require_token(client, store):
    card_id = seed_card(store)
    assert client.post(f"/api/cards/{card_id}/fire").status_code == 401
    assert client.post(f"/api/cards/{card_id}/dismiss").status_code == 401
    assert client.patch(f"/api/cards/{card_id}", json={"title": "x"}).status_code == 401
    assert client.post("/api/run").status_code == 401
    assert store.get_card(card_id)["status"] == "pending"


def test_wrong_token_refused(client):
    client.headers.update({"x-hearth-token": "not-the-token"})
    assert client.get("/api/state").status_code == 401


def test_index_link_sets_cookie_then_works(client):
    landing = client.get(f"/?t={TOKEN}", follow_redirects=False)
    assert landing.status_code == 303
    cookie = landing.cookies["hearth_token"]
    assert cookie == TOKEN
    assert "samesite=strict" in landing.headers["set-cookie"].lower()
    assert "httponly" in landing.headers["set-cookie"].lower()
    # The cookie alone is enough for the dashboard's own page loads.
    client.cookies.set("hearth_token", TOKEN)
    assert client.get("/api/state").status_code == 200


def test_index_without_token_serves_page(client):
    page = client.get("/")
    assert page.status_code == 200 and "Hearth" in page.text


# --- state ----------------------------------------------------------------------------------

def test_state_summary(client, store, cfg):
    seed_items(store)
    seed_card(store)
    state = auth(client).get("/api/state").json()
    assert state["items"] == {"keep": 2, "junk": 0, "sensitive": 1, "pending_kb": 2}
    assert state["cards"] == 1
    assert state["cloud"] == {"enabled": False, "tasks": ["kb", "cards"],
                              "provider": "anthropic", "requests": 0}
    assert state["model"] == "qwen3:4b"
    assert state["sources"]["files"]["enabled"] is True
    assert state["run"]["running"] is False


# --- cards ----------------------------------------------------------------------------------

def test_cards_listing_includes_preview(client, store):
    seed_card(store)
    [card] = auth(client).get("/api/cards").json()
    assert card["title"] == "Save checklist"
    assert card["preview"] == ["Note: Checklist", "Body: - pack"]
    assert set(card["fields"]) == {"title", "body"}


def test_fire_dry_run_then_real(client, store, cfg):
    card_id = seed_card(store)
    auth(client)
    dry = client.post(f"/api/cards/{card_id}/fire?dry_run=true").json()
    assert dry["ok"] and "dry run" in dry["result"]
    assert store.get_card(card_id)["status"] == "pending"

    confirm = client.get("/api/cards").json()[0]["confirm"]
    real = client.post(f"/api/cards/{card_id}/fire", params={"expect": confirm}).json()
    assert real["ok"] and "saved" in real["result"]
    assert (cfg.kb_dir / "Drafts" / "Checklist.md").exists()
    assert store.get_card(card_id)["status"] == "done"
    assert store.recent("audit")[0]["outcome"].startswith("done")

    again = client.post(f"/api/cards/{card_id}/fire", params={"expect": confirm})
    assert again.status_code == 400 and "not pending" in again.json()["error"]


def test_edit_then_fire_uses_new_params(client, store, cfg):
    card_id = seed_card(store)
    auth(client)
    shown = client.get("/api/cards").json()[0]["confirm"]
    edited = client.patch(f"/api/cards/{card_id}", params={"expect": shown},
                          json={"title": "Packing list"}).json()
    assert edited["ok"] and edited["params"]["title"] == "Packing list"
    client.post(f"/api/cards/{card_id}/fire", params={"expect": edited["confirm"]})
    assert (cfg.kb_dir / "Drafts" / "Packing list.md").exists()


def test_fire_needs_the_confirmation_the_page_was_shown(client, store, cfg):
    card_id = seed_card(store)
    auth(client)
    shown = client.get("/api/cards").json()[0]
    assert shown["verb"] == "Save note" and "Drafts" in shown["consequence"]
    missing = client.post(f"/api/cards/{card_id}/fire")
    assert missing.status_code == 400 and "confirmation" in missing.json()["error"]
    client.patch(f"/api/cards/{card_id}", params={"expect": shown["confirm"]},    # another tab
                 json={"title": "Changed elsewhere"})
    stale = client.post(f"/api/cards/{card_id}/fire", params={"expect": shown["confirm"]})
    assert stale.status_code == 409 and stale.json()["changed"] is True
    assert store.get_card(card_id)["status"] == "pending"
    assert not (cfg.kb_dir / "Drafts").exists() and store.recent("audit") == []


def test_edit_rejects_invalid_params(client, store):
    card_id = seed_card(store, "draft_email",
                        {"to": ["a@b.io"], "subject": "Hi", "body": "Text"}, fp="fp2")
    shown = auth(client).get("/api/cards").json()[0]["confirm"]
    bad = client.patch(f"/api/cards/{card_id}", params={"expect": shown},
                       json={"to": "not-an-email"})
    assert bad.status_code == 400 and "email" in bad.json()["error"]
    assert store.get_card(card_id)["params"]["to"] == ["a@b.io"]


def test_edit_rejects_non_object_body(client, store):
    card_id = seed_card(store)
    assert auth(client).patch(f"/api/cards/{card_id}", json=["x"]).status_code == 400


def test_dismiss(client, store):
    card_id = seed_card(store)
    assert auth(client).post(f"/api/cards/{card_id}/dismiss").json()["ok"]
    assert store.get_card(card_id)["status"] == "dismissed"
    assert auth(client).post("/api/cards/999/dismiss").status_code == 404


# --- notes ----------------------------------------------------------------------------------

@pytest.fixture
def notes(cfg):
    root = cfg.kb_dir
    (root / "Topics").mkdir(parents=True)
    (root / "README.md").write_text(f"---\nhearth: managed\n---\n# Hearth Knowledge\n\n"
                                    f"{kb.BEGIN}\n> Portrait here.\n{kb.END}\n")
    (root / "Topics/Work.md").write_text("# Work\n\nBilling API ships Friday.\n")
    return root


def test_notes_listing_and_read(client, notes):
    auth(client)
    paths = [n["path"] for n in client.get("/api/notes").json()]
    assert paths == ["README.md", "Topics/Work.md"]
    body = client.get("/api/note", params={"path": "Topics/Work.md"}).json()
    assert "Billing API" in body["text"]
    readme = client.get("/api/note", params={"path": "README.md"}).json()
    assert "hearth:begin" not in readme["text"] and "Portrait here." in readme["text"]


@pytest.mark.parametrize("path", ["../../.hearth/config.toml", "/etc/passwd", "nope.md"])
def test_note_path_is_checked(client, notes, path):
    assert auth(client).get("/api/note", params={"path": path}).status_code == 404


# --- items and logs -------------------------------------------------------------------------

def test_items_endpoint(client, store):
    seed_items(store)
    items = auth(client).get("/api/items").json()
    assert [i["title"] for i in items] == ["Item 1", "Item 0"]
    assert all(i["verdict"] == "keep" for i in items)


def test_logs_endpoints(client, store):
    store.log_audit(1, "create_note", {}, "done: saved")
    store.log_egress("anthropic", "kb", 10, "[EMAIL_1] said hi", "a" * 64)
    store.log_mcp("claude-desktop", "read_note", ["Topics/Work.md"])
    auth(client)
    assert auth(client).get("/api/logs/audit").json()[0]["outcome"] == "done: saved"
    assert client.get("/api/logs/egress").json()[0]["redacted_preview"] == "[EMAIL_1] said hi"
    assert client.get("/api/logs/mcp_access").json()[0]["client"] == "claude-desktop"
    assert client.get("/api/logs/runs").json() == []
    assert client.get("/api/logs/items").status_code == 404


# --- run ------------------------------------------------------------------------------------

def wait_for_idle(client, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = client.get("/api/state").json()
        if not state["run"]["running"]:
            return state
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def test_run_builds_knowledge_base(client, store, cfg):
    seed_items(store)
    auth(client)
    assert client.post("/api/run", params={"steps": "kb"}).json()["ok"]
    state = wait_for_idle(client)
    assert state["run"]["error"] == ""
    assert any("note(s) written" in line for line in state["run"]["lines"])
    assert (cfg.kb_dir / "README.md").exists()


def test_run_reports_model_failure(cfg, store):
    class Down:
        def chat_json(self, *a, **k):
            raise LocalLLMError("Ollama unreachable at x")

    client = TestClient(web.create_app(cfg, TOKEN, model_factory=Down))
    seed_items(store)
    auth(client)
    client.post("/api/run", params={"steps": "kb"})
    state = wait_for_idle(client)
    assert "Ollama unreachable" in state["run"]["error"]


def test_only_one_run_at_a_time(cfg, store):
    """A second run is refused while the first is still working."""
    import threading

    release = threading.Event()
    started = threading.Event()

    class Blocking:
        def chat_json(self, *a, **k):
            started.set()
            release.wait(timeout=10)
            return '{"text": "done"}'

    client = TestClient(web.create_app(cfg, TOKEN, model_factory=Blocking))
    seed_items(store)
    auth(client)
    assert client.post("/api/run", params={"steps": "kb"}).json()["ok"]
    assert started.wait(timeout=10)

    second = client.post("/api/run", params={"steps": "kb"})
    assert second.status_code == 409 and "already in progress" in second.json()["error"]
    assert client.get("/api/state").json()["run"]["running"] is True

    release.set()
    state = wait_for_idle(client)
    assert state["run"]["running"] is False
    assert client.post("/api/run", params={"steps": "kb"}).json()["ok"]
    wait_for_idle(client)


# --- static assets --------------------------------------------------------------------------

def test_static_files_have_no_external_dependencies(client):
    page = client.get("/").text
    js = client.get("/static/app.js").text
    css = client.get("/static/style.css").text
    for text in (page, js, css):
        assert "http://" not in text.replace("http://127.0.0.1", "")
        assert "https://" not in text
    assert "x-hearth-token" in js


def test_runs_log_shows_problems(client, store):
    run_id = store.start_run()
    store.finish_run(run_id, "partial", {"files.read": 0, "errors": 1,
                                         "problems": {"notes": "needs Full Disk Access: iTerm"}})
    [row] = auth(client).get("/api/logs/runs").json()
    assert row["problems"] == "notes: needs Full Disk Access: iTerm"
    assert "problems" not in row["counters"]


def test_run_now_says_when_nothing_is_new(cfg, store):
    """Pressing Run now twice: the second run must explain that nothing changed."""
    docs = cfg.kb_dir.parent / "Documents"
    docs.mkdir(exist_ok=True)
    (docs / "note.md").write_text("A document with enough text to be worth keeping.")

    class Model(FakeWriterModel):
        def chat_json(self, system, user, schema, max_tokens=512):
            if "cards" in schema.get("properties", {}):
                return '{"cards": []}'
            if "verdict" in schema.get("properties", {}):
                return ('{"verdict": "keep", "title": "Doc", "summary": "The user wrote a doc.",'
                        ' "topics": ["Work"], "people": []}')
            return super().chat_json(system, user, schema, max_tokens)

    client = TestClient(web.create_app(cfg, TOKEN, model_factory=Model))
    auth(client)
    client.post("/api/run")
    first = wait_for_idle(client)["run"]
    assert first["summary"].startswith("Read 1 new item(s): kept 1")
    assert "No new cards this time." in first["summary"]

    client.post("/api/run")
    second = wait_for_idle(client)["run"]
    assert second["summary"].startswith("Nothing new since the last run.")
    assert "No new cards (nothing new to look at)." in second["summary"]
