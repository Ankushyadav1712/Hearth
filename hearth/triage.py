"""On-device triage: one item in, a verdict and a redacted summary out.

Order of checks for every item:
  1. deny-terms in the raw text → sensitive, without calling the model;
  2. the local model judges keep / junk / sensitive and summarises;
  3. output that isn't valid JSON of the right shape → junk (fail closed);
  4. a "keep" whose own title/summary/topics name a sensitive subject → sensitive (backstop
     for model misjudgements);
  5. kept titles and summaries are redacted before they are stored; a deny-term surfacing in
     the model's output → sensitive.
Transport failures (Ollama down) raise LocalLLMError instead of silently dropping data.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Iterable, Protocol

from . import pii
from .sources.base import Item

KEEP, JUNK, SENSITIVE = "keep", "junk", "sensitive"

MAX_TITLE = 80
MAX_SUMMARY = 700
MAX_TOPICS = 2
MAX_PEOPLE = 6

SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": [KEEP, JUNK, SENSITIVE]},
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "topics": {"type": "array", "items": {"type": "string"}},
        "people": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["verdict", "title", "summary", "topics", "people"],
}

SYSTEM = """\
You are the private, on-device memory filter for one person, called "the user". You read ONE \
item from their computer (a document, a note, or a stretch of a chat) and decide whether it is \
worth remembering.

verdict:
- "keep": tells us something useful about the user's life: plans, events, commitments, tasks, \
deadlines, work and projects, relationships, preferences, purchases, travel, decisions, ideas.
- "junk": no lasting personal value: ads, promotions, newsletters, verification codes, automated \
notifications, delivery updates, boilerplate, generic articles or manuals, empty chit-chat \
("ok", "lol", "thanks", "good night").
- "sensitive": the MAIN subject is medical or mental-health details, sex or intimacy, a personal \
crisis, detailed finances (bank statements, balances, tax returns, salary slips), legal trouble, \
passwords or login details, or identity documents.
If an item touches any of those subjects at all (for example a therapy chat that is also about \
rescheduling), it is "sensitive". Ordinary plans, meals, work, errands, shopping and travel are \
NOT sensitive.

If "keep", fill in:
- title: at most 8 words, specific ("Dinner with Sam at Nopa", not "Chat").
- summary: 1 to 4 sentences in the third person ("The user ..."). Concrete facts: who, what, \
when (copy dates exactly as written and never add a year the item doesn't state), where, \
decisions, and anything still to do. Never copy phone \
numbers, emails, addresses, account numbers or codes.
- topics: 1 or 2 broad, lasting areas of the user's life this belongs to, as short \
folder-style names such as "Job Search", "College", "Family", "Fitness", "Lisbon Trip". If the \
item lists existing topics, REUSE one of them whenever it fits, spelled exactly the same; only \
create a new topic when none fits. Never dates, times, one-off events, or vague words like \
"Chat", "Message", "Dinner", "Plans".
- people: names of the other people involved. Never the user and never "Me".
If "junk" or "sensitive": title and summary are "", topics and people are [].

Example: a chat "Sam: Dinner Friday at Nopa, 7pm? / Me: Yes, I'll book" →
{"verdict":"keep","title":"Dinner with Sam at Nopa","summary":"Sam invited the user to dinner \
at Nopa on Friday at 7pm. The user agreed and will book the table.","topics":["Friends"],\
"people":["Sam"]}
Example: "Your OTP is 481516. Do not share it." → {"verdict":"junk","title":"","summary":"",\
"topics":[],"people":[]}
Example: a note about test results and new medication doses → {"verdict":"sensitive",\
"title":"","summary":"","topics":[],"people":[]}
"""

GENERIC_TOPICS = {
    "chat", "chats", "message", "messages", "conversation", "note", "notes", "document",
    "documents", "file", "files", "misc", "miscellaneous", "general", "other", "plans", "plan",
    "dinner", "lunch", "meeting", "today", "tomorrow", "update", "updates", "info", "user",
}
# Deterministic backstop on the model's OWN output: if a "keep" summary is about one of these,
# the model misjudged a sensitive item. Matching the summary (not the raw text) keeps false
# positives low: a document that merely mentions "bank" isn't summarised as a bank statement.
SENSITIVE_PATTERN = re.compile(
    r"(?i)\b(?:"
    r"mental[- ]health|therap(?:y|ist)|psychiatr\w*|psycholog\w*|counsel+ing|panic attacks?"
    r"|anxiety|depress\w*|suicid\w*|self[- ]harm|eating disorder|addiction|rehab"
    r"|diagnos\w*|prescri\w*|medication|dosage|symptoms?|test results?|blood (?:test|work)"
    r"|biopsy|cancer|tumou?r|hiv|std|sti|pregnan\w*|miscarriage|abortion|ivf|fertility"
    r"|sexual\w*|intimate|nude\w*"
    r"|bank statement|account balance|balance of|salary slip|payslip|pay stub|tax return"
    r"|credit score|debt collect\w*|bankrupt\w*|overdraft"
    r"|lawsuit|arrest\w*|court case|criminal|divorce|custody"
    r"|password|passcode|login details|credentials|pin code"
    r")\b"
)

SELF_NAMES = {"me", "user", "the user", "i", "myself", "you", "unknown"}


def describe(item: Item) -> str:
    if item.kind == "file":
        return "a document from the user's files"
    if item.kind == "note":
        return "a note the user wrote"
    if item.kind == "event":
        when = item.meta.get("when", "")
        return f"an event in the user's calendar{f' ({when})' if when else ''}"
    if item.kind == "reminder":
        state = "completed" if item.meta.get("completed") else "open"
        return f"a reminder (to-do) the user wrote, {state}"
    if item.kind == "image":
        how = ("described by an image model" if item.meta.get("method") == "vision"
               else "its text was read by on-device text recognition")
        return f"an image from the user's files (a screenshot or photo); {how}"
    if item.kind == "email":
        direction = "sent by the user" if item.meta.get("sent") else "received by the user"
        return f"an email {direction}"
    chat = item.meta.get("chat", "someone")
    if item.meta.get("group"):
        return f'a group chat named "{chat}"; lines starting with "Me:" were written by the user'
    return f'a chat between the user ("Me") and {chat}'


def user_prompt(item: Item, known_topics: Iterable[str] = ()) -> str:
    date = time.strftime("%Y-%m-%d", time.localtime(item.ts))
    known = ", ".join(known_topics)
    return (
        f"Item type: {describe(item)}\n"
        f"Title: {' '.join(item.title.split())}\n"      # a file name may hold line breaks
        f"Date: {date}\n"
        + (f"Existing topics (reuse one if it fits): {known}\n" if known else "")
        + f"-----\n{item.text}\n-----\n"
        "Return the JSON for this item."
    )


class JsonModel(Protocol):
    def chat_json(self, system: str, user: str, schema: dict, max_tokens: int = ...) -> str: ...


@dataclass
class Outcome:
    verdict: str
    title: str = ""
    summary: str = ""
    topics: list[str] = field(default_factory=list)
    people: list[str] = field(default_factory=list)
    reason: str = ""          # why a non-keep verdict was reached (no content)


def _clean(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _topic(value) -> str:
    text = _clean(value, 40).strip(" .,:;#-")
    if not text or text.casefold() in GENERIC_TOPICS:
        return ""
    if re.search(r"\d{1,2}[:/.-]\d{1,2}", text) or re.fullmatch(r"[\d\s]+", text):
        return ""  # dates and times aren't themes
    return text[0].upper() + text[1:]


def _dedupe(values, limit: int) -> list[str]:
    out, seen = [], set()
    for v in values:
        key = v.casefold()
        if v and key not in seen:
            seen.add(key)
            out.append(v)
    return out[:limit]


def parse(raw: str) -> Outcome:
    """Validate model output. Anything malformed becomes junk (fail closed)."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return Outcome(JUNK, reason="unparseable model output")
    if not isinstance(data, dict) or data.get("verdict") not in (KEEP, JUNK, SENSITIVE):
        return Outcome(JUNK, reason="invalid verdict")
    if data["verdict"] != KEEP:
        return Outcome(data["verdict"], reason="model")

    title = _clean(data.get("title"), MAX_TITLE)
    summary = _clean(data.get("summary"), MAX_SUMMARY)
    if not summary:
        return Outcome(JUNK, reason="kept without a summary")
    topics = data.get("topics") if isinstance(data.get("topics"), list) else []
    people = data.get("people") if isinstance(data.get("people"), list) else []
    return Outcome(
        KEEP,
        title=title or summary[:MAX_TITLE],
        summary=summary,
        topics=_dedupe((_topic(t) for t in topics), MAX_TOPICS),
        people=_dedupe(
            (p for p in (_clean(p, 60) for p in people) if p.casefold() not in SELF_NAMES),
            MAX_PEOPLE,
        ),
    )


YEAR_RE = re.compile(r",?\s+((?:19|20)\d{2})\b(?!\s*[-/:]\d)")


def strip_invented_years(text: str, source: str) -> str:
    """Small models append the current year to dates ("October 20, 2026"). Drop any year the
    source item never mentions."""
    return YEAR_RE.sub(lambda m: m.group(0) if m.group(1) in source else "", text)


def triage(item: Item, model: JsonModel, redactor: pii.Redactor,
           self_names: Iterable[str] = (), known_topics: Iterable[str] = ()) -> Outcome:
    if redactor.denied_term(f"{item.title}\n{item.text}") is not None:
        return Outcome(SENSITIVE, reason="deny-term")

    outcome = parse(model.chat_json(SYSTEM, user_prompt(item, known_topics), SCHEMA))
    if outcome.verdict != KEEP:
        return outcome

    source_text = f"{item.title}\n{item.text}"
    outcome.title = strip_invented_years(outcome.title, source_text)
    outcome.summary = strip_invented_years(outcome.summary, source_text)

    mine = {n.casefold() for n in self_names} | {
        part.casefold() for n in self_names for part in n.split()
    }
    outcome.people = [p for p in outcome.people if p.casefold() not in mine]

    judged = " ".join([outcome.title, outcome.summary, *outcome.topics])
    if SENSITIVE_PATTERN.search(judged):
        return Outcome(SENSITIVE, reason="sensitive subject in summary")

    try:
        outcome.title = redactor.redact(outcome.title).text
        outcome.summary = redactor.redact(outcome.summary).text
        outcome.topics = [t for t in outcome.topics if redactor.redact(t).text == t]
        outcome.people = [p for p in outcome.people if redactor.redact(p).text == p]
    except pii.DeniedContent:
        return Outcome(SENSITIVE, reason="deny-term in summary")
    return outcome
