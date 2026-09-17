import io
import json
import tomllib

import httpx
import pytest

from hearth import cli, config, llm, pii
from hearth.store import Store

R = pii.Redactor()


def make_cfg(enabled=True, provider="anthropic", tasks=("kb", "cards"), url="", deny=()):
    cfg = config.parse(tomllib.loads(config.DEFAULT_CONFIG))
    cfg.cloud.enabled = enabled
    cfg.cloud.provider = provider
    cfg.cloud.tasks = list(tasks)
    cfg.cloud.url = url
    cfg.privacy.deny_terms = list(deny)
    return cfg


class Recorder:
    """httpx transport that records requests and returns a canned reply."""

    def __init__(self, reply=None, status=200):
        self.requests = []
        self.reply = reply
        self.status = status

    def __call__(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, json=self.reply)


def guard_with(rec, cfg=None, api_key="test-key"):
    cfg = cfg or make_cfg()
    http = httpx.Client(transport=httpx.MockTransport(rec))
    cls = llm.AnthropicClient if cfg.cloud.provider == "anthropic" else llm.OpenAIClient
    client = cls(cfg.cloud, http, api_key)
    client.provider = cfg.cloud.provider
    store = Store()
    return llm.EgressGuard(cfg, store, client=client), store


ANTHROPIC_OK = {"content": [{"type": "text", "text": "hello"}]}
OPENAI_OK = {"choices": [{"message": {"content": "hi"}}]}


def test_anthropic_request_is_redacted_and_logged():
    rec = Recorder(ANTHROPIC_OK)
    guard, store = guard_with(rec)
    reply = guard.complete("kb", R.redact("Summarise."), R.redact("Sam is sam@x.com"))
    assert reply == "hello"

    [req] = rec.requests
    body = json.loads(req.content)
    assert req.url == "https://api.anthropic.com/v1/messages"
    assert req.headers["x-api-key"] == "test-key"
    assert body["system"] == "Summarise."
    assert body["messages"][0]["content"] == "Sam is [EMAIL_1]"
    assert "sam@x.com" not in req.content.decode()

    [row] = store.recent("egress")
    assert row["provider"] == "anthropic" and row["task"] == "kb"
    assert row["redacted_preview"] == "Sam is [EMAIL_1]"
    assert row["bytes"] > 0 and len(row["sha256"]) == 64


def test_openai_compatible_endpoint():
    rec = Recorder(OPENAI_OK)
    cfg = make_cfg(provider="openai_compatible", url="http://127.0.0.1:1234/v1/")
    guard, store = guard_with(rec, cfg, api_key="")
    assert guard.complete("cards", R.redact("sys"), R.redact("user")) == "hi"
    [req] = rec.requests
    assert str(req.url) == "http://127.0.0.1:1234/v1/chat/completions"
    assert "authorization" not in req.headers
    body = json.loads(req.content)
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert store.recent("egress")[0]["provider"] == "openai_compatible"


def test_raw_strings_are_rejected():
    rec = Recorder(ANTHROPIC_OK)
    guard, store = guard_with(rec)
    with pytest.raises(TypeError):
        guard.complete("kb", "raw instructions", R.redact("x"))
    with pytest.raises(TypeError):
        guard.complete("kb", R.redact("x"), "raw content from chat.db")
    assert rec.requests == [] and store.recent("egress") == []


@pytest.mark.parametrize("cfg, task, message", [
    (make_cfg(enabled=False), "kb", "disabled"),
    (make_cfg(tasks=["kb"]), "cards", "not enabled for task"),
    (make_cfg(), "triage", "may never use the cloud"),
])
def test_policy_refusals_send_nothing(cfg, task, message):
    rec = Recorder(ANTHROPIC_OK)
    guard, store = guard_with(rec, cfg)
    with pytest.raises(llm.EgressRefused, match=message):
        guard.complete(task, R.redact("x"), R.redact("y"))
    assert rec.requests == [] and store.recent("egress") == []


def test_deny_term_in_payload_is_refused():
    rec = Recorder(ANTHROPIC_OK)
    guard, store = guard_with(rec, make_cfg(deny=["falcon"]))
    content = R.redact("Project Falcon launch")  # redactor built without deny-terms
    with pytest.raises(llm.EgressRefused, match="deny-term"):
        guard.complete("kb", R.redact("x"), content)
    assert rec.requests == []


def test_leftover_identifier_is_refused(monkeypatch):
    rec = Recorder(ANTHROPIC_OK)
    guard, _ = guard_with(rec)
    # Simulate a redactor bug: SafeText that still carries an email.
    leaky = pii.SafeText("contact a@b.io", _mint=pii._MINT)
    with pytest.raises(llm.EgressRefused, match="EMAIL"):
        guard.complete("kb", R.redact("x"), leaky)
    assert rec.requests == []


def test_provider_error_is_logged_but_not_echoed():
    rec = Recorder({"error": {"message": "echo of sam@x.com"}}, status=500)
    guard, store = guard_with(rec)
    with pytest.raises(llm.CloudError) as e:
        guard.complete("kb", R.redact("x"), R.redact("y"))
    assert "HTTP 500" in str(e.value) and "sam@x.com" not in str(e.value)
    assert len(store.recent("egress")) == 1


def test_network_failure_raises_cloud_error():
    def boom(request):
        raise httpx.ConnectError("down")
    guard, _ = guard_with(boom)
    with pytest.raises(llm.CloudError, match="ConnectError"):
        guard.complete("kb", R.redact("x"), R.redact("y"))


@pytest.mark.parametrize("reply", [{"content": []}, {"weird": 1}])
def test_malformed_anthropic_reply(reply):
    guard, _ = guard_with(Recorder(reply))
    with pytest.raises(llm.CloudError):
        guard.complete("kb", R.redact("x"), R.redact("y"))


@pytest.mark.parametrize("reply", [{"choices": []}, {"choices": [{"message": {"content": None}}]}])
def test_malformed_openai_reply(reply):
    guard, _ = guard_with(Recorder(reply), make_cfg(provider="openai"))
    with pytest.raises(llm.CloudError):
        guard.complete("kb", R.redact("x"), R.redact("y"))


def test_missing_api_key_refuses(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    guard = llm.EgressGuard(make_cfg(), Store())
    with pytest.raises(llm.EgressRefused, match="ANTHROPIC_API_KEY"):
        guard.complete("kb", R.redact("x"), R.redact("y"))
    assert guard.store.recent("egress") == []


def test_make_client_picks_provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    client = llm.make_client(make_cfg(provider="openai").cloud)
    assert isinstance(client, llm.OpenAIClient) and client.provider == "openai"


def test_allowed():
    guard = llm.EgressGuard(make_cfg(tasks=["kb"]), Store())
    assert guard.allowed("kb") and not guard.allowed("cards")


# --- CLI ------------------------------------------------------------------------------------

def test_cli_egress_empty(capsys):
    assert cli.main(["egress"]) == 0
    out = capsys.readouterr().out
    assert "Cloud: OFF" in out and "Nothing has been sent" in out


def test_cli_egress_lists_requests(capsys):
    with Store() as s:
        s.log_egress("anthropic", "kb", 42, "Sam is [EMAIL_1]", "a" * 64)
    assert cli.main(["egress", "-v"]) == 0
    out = capsys.readouterr().out
    assert "anthropic" in out and "42 bytes" in out and "[EMAIL_1]" in out


def test_cli_redact(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("mail sam@x.com"))
    assert cli.main(["redact"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("mail [EMAIL_1]")
    assert "EMAIL" in captured.err


def test_cli_redact_deny_term(monkeypatch, capsys, hearth_home):
    path, _ = config.write_default()
    path.write_text(path.read_text().replace("deny_terms = []", 'deny_terms = ["therapy"]'))
    monkeypatch.setattr("sys.stdin", io.StringIO("therapy notes"))
    assert cli.main(["redact"]) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and "therapy" not in captured.err
