import json

import httpx
import pytest

from hearth import config, pii, triage
from hearth.llm import LocalLLMError, OllamaClient
from hearth.sources.base import Item


class FakeModel:
    """Returns canned replies in order and records prompts."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def chat_json(self, system, user, schema, max_tokens=512):
        self.calls.append(user)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


def keep(**kw):
    base = {"verdict": "keep", "title": "Dinner with Sam", "summary": "The user will meet Sam.",
            "topics": ["Friends"], "people": ["Sam"]}
    return {**base, **kw}


def item(text="Sam: dinner?\nMe: yes", kind="chat", **meta):
    return Item("imessage", "k1", kind, "Chat with Sam", text, 1_750_000_000,
                {"chat": "Sam", **meta})


R = pii.Redactor()


# --- parse ----------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, reason", [
    ("not json", "unparseable"),
    ("[1, 2]", "invalid verdict"),
    ('{"verdict": "maybe"}', "invalid verdict"),
    (json.dumps(keep(summary="  ")), "without a summary"),
    (None, "unparseable"),
])
def test_parse_fails_closed(raw, reason):
    out = triage.parse(raw)
    assert out.verdict == "junk" and reason in out.reason


def test_parse_non_keep_drops_content():
    out = triage.parse(json.dumps({"verdict": "sensitive", "title": "Blood test",
                                   "summary": "HbA1c 7.9", "topics": [], "people": []}))
    assert out.verdict == "sensitive" and out.title == "" and out.summary == ""


def test_parse_cleans_fields():
    out = triage.parse(json.dumps(keep(
        title="  Very   long " + "x" * 200,
        summary="line one\n\nline two",
        topics=["chat", "lisbon trip", "Lisbon Trip", "2026-10-12", "7:30", "Work", "Family",
                "Extra", 5],
        people=["Me", "the user", "Sam", "sam", "", None, "Priya"],
    )))
    assert len(out.title) == triage.MAX_TITLE and out.title.endswith("…")
    assert out.summary == "line one line two"
    assert out.topics == ["Lisbon trip", "Work", "Family"]
    assert out.people == ["Sam", "Priya"]


def test_parse_missing_lists_and_title():
    out = triage.parse(json.dumps({"verdict": "keep", "summary": "The user bought a bike.",
                                   "topics": "x", "people": None}))
    assert out.title == "The user bought a bike." and out.topics == [] and out.people == []


# --- triage ---------------------------------------------------------------------------------

def test_keep_is_redacted():
    model = FakeModel(keep(title="Call 415-555-0134", summary="Email sam@x.com about rent.",
                           topics=["Rent", "sam@x.com"], people=["Sam", "+1 415 555 0134"]))
    out = triage.triage(item(), model, R)
    assert out.verdict == "keep"
    assert out.title == "Call [PHONE_1]"
    assert out.summary == "Email [EMAIL_1] about rent."
    assert out.topics == ["Rent"] and out.people == ["Sam"]


def test_deny_term_skips_model():
    model = FakeModel(keep())
    out = triage.triage(item("about Project Falcon"), model, pii.Redactor(["project falcon"]))
    assert out.verdict == "sensitive" and out.reason == "deny-term"
    assert model.calls == []


def test_deny_term_in_model_output():
    model = FakeModel(keep(summary="The user discussed Falcon."))
    out = triage.triage(item("unrelated text"), model, pii.Redactor(["falcon"]))
    assert out.verdict == "sensitive" and out.summary == ""


@pytest.mark.parametrize("field, value", [
    ("summary", "The user said panic attacks returned; the therapist moved the session."),
    ("topics", ["Mental Health"]),
    ("title", "New medication dosage"),
    ("summary", "The user's bank statement shows the account balance."),
    ("summary", "Sam shared the Netflix password."),
])
def test_sensitive_backstop(field, value):
    out = triage.triage(item(), FakeModel(keep(**{field: value})), R)
    assert out.verdict == "sensitive" and out.reason == "sensitive subject in summary"
    assert out.summary == ""


@pytest.mark.parametrize("summary", [
    "The user booked flights to Lisbon.",
    "Priya asked for the Q3 deck before the review.",
    "The user's gym membership renews on October 1.",
])
def test_backstop_leaves_ordinary_items(summary):
    assert triage.triage(item(), FakeModel(keep(summary=summary)), R).verdict == "keep"


def test_model_errors_propagate():
    with pytest.raises(LocalLLMError):
        triage.triage(item(), FakeModel(LocalLLMError("down")), R)


def test_prompt_describes_item():
    model = FakeModel(keep())
    triage.triage(item(group=True, chat="Hiking Crew"), model, R)
    assert 'group chat named "Hiking Crew"' in model.calls[0]
    assert "Sam: dinner?" in model.calls[0]
    assert "Date: 2025-06-15" in model.calls[0]
    assert "a document" in triage.describe(Item("files", "k", "file", "t", "x", 0))
    assert "a note" in triage.describe(Item("notes", "k", "note", "t", "x", 0))
    assert '("Me") and Sam' in triage.describe(item())


# --- Ollama client --------------------------------------------------------------------------

def ollama(handler):
    cfg = config.LocalLLM(model="qwen3:4b", url="http://127.0.0.1:11434/")
    return OllamaClient(cfg, httpx.Client(transport=httpx.MockTransport(handler)))


def test_ollama_request_shape():
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"message": {"content": '{"verdict":"junk"}'}})

    out = ollama(handler).chat_json("sys", "usr", {"type": "object"}, max_tokens=99)
    assert out == '{"verdict":"junk"}'
    assert seen["url"] == "http://127.0.0.1:11434/api/chat"
    body = seen["body"]
    assert body["model"] == "qwen3:4b" and body["stream"] is False and body["think"] is False
    assert body["format"] == {"type": "object"}
    assert body["options"]["num_ctx"] == OllamaClient.NUM_CTX
    assert body["options"]["num_predict"] == 99
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


@pytest.mark.parametrize("response, message", [
    (httpx.Response(404, json={"error": "model not found"}), "ollama pull qwen3:4b"),
    (httpx.Response(500, json={}), "HTTP 500"),
    (httpx.Response(200, json={"oops": 1}), "unexpected"),
    (httpx.Response(200, text="<html>"), "unexpected"),
])
def test_ollama_errors(response, message):
    with pytest.raises(LocalLLMError, match=message):
        ollama(lambda req: response).chat_json("s", "u", {})


def test_ollama_unreachable():
    def refuse(req):
        raise httpx.ConnectError("refused")
    with pytest.raises(LocalLLMError, match="unreachable"):
        ollama(refuse).chat_json("s", "u", {})


def test_self_names_are_not_people():
    model = FakeModel(keep(people=["Ankush", "Ankush Yadav", "Sam", "Priya Yadav"]))
    out = triage.triage(item(), model, R, self_names=["Ankush Yadav"])
    assert out.people == ["Sam", "Priya Yadav"]


@pytest.mark.parametrize("summary, text, expected", [
    ("Luis starts on October 20, 2026.", "Luis starts Oct 20", "Luis starts on October 20."),
    ("Due October 5, 2026, and Nov 1 2026.", "due oct 5", "Due October 5, and Nov 1."),
    ("Starts November 3, 2026.", "starting November 3, 2026", "Starts November 3, 2026."),
    ("Founded in 1999 by Sam.", "founded 1999", "Founded in 1999 by Sam."),
    ("Invoice 2026-10-01 is due.", "invoice", "Invoice 2026-10-01 is due."),
])
def test_invented_years_are_removed(summary, text, expected):
    assert triage.strip_invented_years(summary, text) == expected


def test_triage_applies_year_check():
    model = FakeModel(keep(summary="Dinner on Friday, October 3, 2026."))
    out = triage.triage(item("Sam: dinner Friday Oct 3?"), model, R)
    assert out.summary == "Dinner on Friday, October 3."
