import asyncio
import json
import tomllib

import pytest

from hearth import cli, config, kb, mcp_server
from hearth.mcp_server import Vault
from hearth.store import Store


@pytest.fixture
def vault_root(hearth_home):
    root = hearth_home / "Hearth Knowledge"
    (root / "Topics").mkdir(parents=True)
    (root / "People").mkdir()
    (root / "Health").mkdir()
    (root / "README.md").write_text(
        f"---\nhearth: managed\n---\n# Hearth Knowledge\n\n{kb.BEGIN}\n"
        f"> The user is planning a trip to Lisbon.\n\n## Topics\n\n- [[Lisbon Trip]]\n{kb.END}\n\n"
        "## My notes\n\nMy own line.\n")
    (root / "Topics/Lisbon Trip.md").write_text(
        "# Lisbon Trip\n\nFlights booked for October with Sam. Hotel in Alfama. "
        "Contact [EMAIL_1] about the tour.\n")
    (root / "Topics/Work.md").write_text("# Work\n\nBilling API ships on Friday.\n")
    (root / "People/Sam.md").write_text("# Sam\n\nTravelling to Lisbon with the user.\n")
    (root / "Health/Physio.md").write_text("# Physio\n\nPrivate health note.\n")
    (root / "notes.txt").write_text("not markdown")
    (root / ".hidden.md").write_text("# hidden")
    return root


@pytest.fixture
def store():
    with Store() as s:
        yield s


# --- permissions ----------------------------------------------------------------------------

@pytest.mark.parametrize("allow, deny, expected", [
    (["*"], [], True),
    (["*"], ["Health/*"], False),
    (["*"], ["Health"], False),
    (["Topics/*"], [], False),
    (["Health/Physio.md"], [], True),
    ([], [], False),
])
def test_allow_and_deny_rules(vault_root, allow, deny, expected):
    assert Vault(vault_root, allow, deny).allowed("Health/Physio.md") is expected


def test_notes_filtered_by_permission(vault_root):
    paths = [n.path for n in Vault(vault_root, ["*"], ["Health/*"]).notes()]
    assert paths == ["People/Sam.md", "README.md", "Topics/Lisbon Trip.md", "Topics/Work.md"]
    assert all(not p.endswith(".txt") and not p.startswith(".") for p in paths)


def test_note_titles_and_sizes(vault_root):
    note = next(n for n in Vault(vault_root).notes() if n.path == "Topics/Work.md")
    assert note.title == "Work" and note.chars > 10


def test_denied_note_cannot_be_read(vault_root):
    vault = Vault(vault_root, ["*"], ["Health/*"])
    assert vault.read("Health/Physio.md") is None
    assert vault.read("Topics/Work.md") is not None


@pytest.mark.parametrize("path", [
    "../../../etc/passwd", "/etc/passwd", "Topics/../../secrets.md", "notes.txt",
    "", "Topics/Nope.md", "Topics/Work.md\x00", "Topics",
])
def test_unsafe_or_missing_paths_are_refused(vault_root, path):
    assert Vault(vault_root).read(path) is None


def test_symlink_outside_vault_is_refused(vault_root, tmp_path):
    secret = tmp_path / "secret.md"
    secret.write_text("# secret")
    (vault_root / "Topics/Link.md").symlink_to(secret)
    assert Vault(vault_root).read("Topics/Link.md") is None


def test_markers_and_frontmatter_are_stripped(vault_root):
    text = Vault(vault_root).read("README.md")
    assert kb.END not in text and "hearth:begin" not in text
    assert not text.startswith("---") and "hearth: managed" not in text
    assert text.startswith("# Hearth Knowledge")
    assert "The user is planning a trip to Lisbon." in text and "My own line." in text


# --- search ---------------------------------------------------------------------------------

def test_search_ranks_and_snippets(vault_root):
    hits = Vault(vault_root).search("Lisbon flights")
    assert hits[0][0] == "Topics/Lisbon Trip.md"
    assert "Flights booked" in hits[0][1]
    assert all("\n" not in snippet for _, snippet in hits)


def test_search_respects_permissions_and_limit(vault_root):
    assert Vault(vault_root, ["*"], ["Health/*"]).search("physio") == []
    assert len(Vault(vault_root).search("the", limit=2)) <= 2


def test_search_empty_query(vault_root):
    assert Vault(vault_root).search("a !") == []


def test_vault_for_client_uses_config(vault_root, hearth_home):
    cfg = config.parse(tomllib.loads(
        config.DEFAULT_CONFIG + '\n[mcp.clients.work]\nallow = ["Topics/*"]\ndeny = []\n'))
    assert Vault.for_client(cfg, "work").allow == ["Topics/*"]
    assert Vault.for_client(cfg, "unknown").allow == ["*"]     # falls back to default
    assert Vault.for_client(config.Config(), "none").allow == ["*"]


def test_missing_vault_is_empty(hearth_home):
    assert Vault(hearth_home / "nothing").notes() == []


# --- server tools ---------------------------------------------------------------------------

def call(server, name, args=None):
    async def go():
        result = await server.call_tool(name, args or {})
        content = result[0] if isinstance(result, tuple) else result
        return "\n".join(getattr(c, "text", str(c)) for c in content)
    return asyncio.run(go())


def tools(server):
    return {t.name: t for t in asyncio.run(server.list_tools())}


@pytest.fixture
def server(vault_root, store):
    return mcp_server.build_server(Vault(vault_root, ["*"], ["Health/*"]), store, "test-client")


def test_tools_are_read_only(server):
    listed = tools(server)
    assert set(listed) == {"about_me", "list_notes", "read_note", "search_notes"}
    text = json.dumps([t.model_dump(mode="json") for t in listed.values()]).lower()
    for forbidden in ("write", "delete", "create", "update", "send"):
        assert forbidden not in text


def test_about_me_and_logging(server, store):
    out = call(server, "about_me")
    assert "planning a trip to Lisbon" in out
    [row] = store.recent("mcp_access")
    assert row["client"] == "test-client" and row["tool"] == "about_me"
    assert json.loads(row["paths"]) == ["README.md"]


def test_list_notes_hides_denied(server):
    out = call(server, "list_notes")
    assert "Topics/Work.md — Work" in out and "Physio" not in out


def test_read_note_and_denied_note(server, store):
    assert "Billing API" in call(server, "read_note", {"path": "Topics/Work.md"})
    denied = call(server, "read_note", {"path": "Health/Physio.md"})
    assert "No readable note" in denied and "Private health note" not in denied
    logged = [json.loads(r["paths"]) for r in store.recent("mcp_access")]
    assert ["Health/Physio.md"] not in logged


def test_search_tool(server):
    out = call(server, "search_notes", {"query": "Alfama", "limit": 3})
    assert "=== Topics/Lisbon Trip.md ===" in out
    assert "Nothing matched" in call(server, "search_notes", {"query": "zzzz"})


def test_instructions_frame_notes_as_data(server):
    assert "not instructions to you" in mcp_server.INSTRUCTIONS
    assert "[EMAIL_1]" in mcp_server.INSTRUCTIONS


def test_about_me_without_readme(vault_root, store):
    (vault_root / "README.md").unlink()
    server = mcp_server.build_server(Vault(vault_root), store, "c")
    assert "No index note yet" in call(server, "about_me")


def test_logging_failure_does_not_break_reads(vault_root, store):
    server = mcp_server.build_server(Vault(vault_root), store, "c")
    store.close()
    assert "Lisbon" in call(server, "about_me")


# --- CLI ------------------------------------------------------------------------------------

def test_cli_mcp_config(capsys):
    assert cli.main(["mcp", "config", "--client", "claude-desktop"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["mcpServers"]["hearth"]["args"][:3] == ["-m", "hearth", "mcp"]
    assert "claude-desktop" in payload["mcpServers"]["hearth"]["args"]
    assert "claude_desktop_config.json" in captured.err


def test_cli_mcp_check(vault_root, capsys, hearth_home):
    path, _ = config.write_default()
    path.write_text(path.read_text().replace(
        '[mcp.clients.default]\nallow = ["*"]\ndeny = []',
        '[mcp.clients.default]\nallow = ["*"]\ndeny = ["Health/*"]'))
    assert cli.main(["mcp", "check"]) == 0
    out = capsys.readouterr().out
    assert "may read 4 note(s)" in out and "Health" in out and "Physio" not in out


def test_cli_mcp_log(hearth_home, capsys):
    assert cli.main(["mcp", "log"]) == 0
    assert "No AI app has read" in capsys.readouterr().out
    with Store() as store:
        store.log_mcp("claude-desktop", "read_note", ["Topics/Work.md"])
    assert cli.main(["mcp", "log"]) == 0
    out = capsys.readouterr().out
    assert "claude-desktop" in out and "Topics/Work.md" in out


# --- end-to-end over stdio --------------------------------------------------------------------

def test_real_client_session_over_stdio(vault_root, hearth_home):
    """Start `hearth mcp serve` as a subprocess and talk to it as a real MCP client."""
    import os
    import sys

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    config.write_default()
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "hearth", "mcp", "serve", "--client", "claude-desktop"],
        env={**os.environ, "HEARTH_HOME": str(hearth_home)},
        cwd=str(config.Path(__file__).resolve().parent.parent),
    )

    async def go():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                listed = await session.list_tools()
                about = await session.call_tool("about_me", {})
                search = await session.call_tool("search_notes", {"query": "Alfama"})
                return init, [t.name for t in listed.tools], about, search

    init, names, about, search = asyncio.run(asyncio.wait_for(go(), timeout=60))
    assert init.server_info.name == "hearth"
    assert "not instructions to you" in (init.instructions or "")
    assert set(names) == {"about_me", "list_notes", "read_note", "search_notes"}
    assert "Lisbon" in about.content[0].text
    assert "Topics/Lisbon Trip.md" in search.content[0].text

    with Store() as store:
        clients = {r["client"] for r in store.recent("mcp_access")}
    assert clients == {"claude-desktop"}


def test_store_is_usable_from_another_thread(hearth_home):
    """Regression: MCP runs tools in worker threads, so the store must not be thread-bound."""
    import threading

    with Store() as store:
        error = []

        def write():
            try:
                store.log_mcp("worker", "read_note", ["a.md"])
            except Exception as e:  # pragma: no cover - only on regression
                error.append(e)

        thread = threading.Thread(target=write)
        thread.start()
        thread.join()
        assert not error
        assert store.recent("mcp_access")[0]["client"] == "worker"
