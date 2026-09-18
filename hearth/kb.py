"""The knowledge base: an Obsidian-compatible folder of Markdown notes built from kept items.

    ~/Hearth Knowledge/
        README.md            index + a short portrait of the user
        Topics/<Topic>.md    overview, people, related topics, timeline
        People/<Name>.md     topics and mentions

Ownership rules (the user always wins):
  * Hearth only rewrites text between BEGIN and END markers; everything else is the user's.
  * `hearth: locked` in a note's frontmatter freezes the whole note.
  * A note whose markers were removed is treated as user-owned and never touched.
  * A note the user deleted is remembered and never recreated (unless restore=True).

Every build re-renders all notes from the database (cheap and deterministic, so removed or
reclassified items disappear), but only asks a model to rewrite overviews for topics that
received new items. Files are only written when their content actually changes.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from . import config, pii
from .llm import EgressGuard
from .store import Store

BEGIN = "<!-- hearth:begin (Hearth rewrites this section; add your own notes outside it) -->"
END = "<!-- hearth:end -->"
BEGIN_RE = re.compile(r"<!-- hearth:begin[^>]*-->")
LOCKED_RE = re.compile(r"\A---\n(?:.*\n)*?hearth:\s*locked\s*\n(?:.*\n)*?---", re.M)

INBOX = "Inbox"
TIMELINE_LIMIT = 60
OVERVIEW_WORDS = 120
PORTRAIT_WORDS = 160
OVERVIEW_INPUT_CHARS = 3500

OVERVIEW_SYSTEM = f"""\
You maintain one note in a person's private knowledge base. Using the previous overview (if \
any) and the dated entries, write an up-to-date overview of this subject in at most \
{OVERVIEW_WORDS} words: what it is, the current state, key dates and people, and anything \
still open. Third person ("The user ..."). Use only facts from the input: never add years, \
dates, reasons or details that the entries don't state. Plain prose, no headings, no lists, \
no links. Keep placeholders like [EMAIL_1] exactly as written. \
Return JSON: {{"text": "..."}}"""

PORTRAIT_SYSTEM = f"""\
Write a short portrait of the user for the front page of their private knowledge base, in at \
most {PORTRAIT_WORDS} words: what they are working on, what matters in their life right now, \
and who they spend time with. Third person ("The user ..."). Use only facts from the topic \
overviews given; never add years, dates or details they don't state. Plain prose, no \
headings or lists. Return JSON: {{"text": "..."}}"""

TEXT_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}


# --- names, paths, text safety --------------------------------------------------------------


def canonical(name: str) -> str:
    key = re.sub(r"[^0-9a-z]+", "", name.casefold())
    return key[:-1] if len(key) > 3 and key.endswith("s") else key


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|#^\[\]\x00-\x1f]', " ", name)
    cleaned = " ".join(cleaned.split()).strip(" .")
    return cleaned[:80] or "Untitled"


def inline(text: str) -> str:
    """Make untrusted text safe to embed in a managed section (single line, no markers)."""
    text = " ".join((text or "").split())
    text = text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    return text.replace("[[", "[ [").replace("]]", "] ]")


class NameIndex:
    """Merges spelling variants ("Lisbon trip", "Lisbon Trips") onto one display name."""

    def __init__(self, known: list[str] = ()):
        self.by_key: dict[str, str] = {}
        for name in known:
            self.resolve(name)

    def resolve(self, name: str) -> str:
        key = canonical(name)
        if not key:
            return ""
        if key in self.by_key:
            return self.by_key[key]
        close = difflib.get_close_matches(key, list(self.by_key), n=1, cutoff=0.88)
        if close:
            self.by_key[key] = self.by_key[close[0]]
        else:
            self.by_key[key] = name.strip()
        return self.by_key[key]


# --- note files -----------------------------------------------------------------------------


def is_locked(text: str) -> bool:
    return bool(LOCKED_RE.search(text))


def merge(existing: str | None, title: str, kind: str, managed: str) -> str | None:
    """New file content, or None if the user owns this note and it must not be touched."""
    block = f"{BEGIN}\n{managed.strip()}\n{END}"
    if existing is None:
        return (f"---\nhearth: managed\ntype: {kind}\n---\n# {title}\n\n{block}\n\n"
                "## My notes\n\n")
    if is_locked(existing):
        return None
    start = BEGIN_RE.search(existing)
    end = existing.find(END, start.end()) if start else -1
    if not start or end < 0:
        return None
    return existing[: start.start()] + block + existing[end + len(END):]


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hearth-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.chmod(tmp, config.FILE_MODE)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- writers (who composes overviews) -------------------------------------------------------


class Writer(Protocol):
    name: str

    def compose(self, system: str, user: str) -> str: ...


class LocalWriter:
    name = "local"

    def __init__(self, model):
        self.model = model

    def compose(self, system: str, user: str) -> str:
        return _text_from(self.model.chat_json(system, user, TEXT_SCHEMA, max_tokens=400))


class CloudWriter:
    """Composes via the egress guard. Inputs are already-redacted summaries; they are redacted
    again here because the guard only accepts SafeText."""

    name = "cloud"

    def __init__(self, guard: EgressGuard):
        self.guard = guard

    def compose(self, system: str, user: str) -> str:
        r = self.guard.redactor
        return _text_from(self.guard.complete("kb", r.redact(system), r.redact(user), 800))


def _text_from(raw: str) -> str:
    try:
        data = json.loads(raw)
        text = data.get("text", "") if isinstance(data, dict) else ""
    except ValueError:
        text = raw  # cloud models may answer in plain prose
    return inline(text)


def pick_writer(cfg: config.Config, store: Store, model) -> Writer:
    guard = EgressGuard(cfg, store)
    return CloudWriter(guard) if guard.allowed("kb") else LocalWriter(model)


# --- building -------------------------------------------------------------------------------


@dataclass
class BuildResult:
    written: list[str] = field(default_factory=list)
    unchanged: int = 0
    skipped_user_owned: list[str] = field(default_factory=list)
    skipped_deleted: list[str] = field(default_factory=list)
    overviews: int = 0
    items: int = 0


def _date(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts or 0))


def _link(target_stem: str, label: str) -> str:
    return f"[[{target_stem}]]" if target_stem == label else f"[[{target_stem}|{label}]]"


class Builder:
    def __init__(self, cfg: config.Config, store: Store, writer: Writer,
                 root: Path | None = None, restore: bool = False, fresh: bool = False,
                 progress=None):
        self.cfg = cfg
        self.fresh = fresh  # rebuild: don't feed old overviews back in
        self.store = store
        self.writer = writer
        self.root = root or cfg.kb_dir
        self.restore = restore
        self.progress = progress or (lambda msg: None)
        self.result = BuildResult()
        self.self_names = {n.casefold() for n in cfg.profile.names}

    # paths ---------------------------------------------------------------------------------

    def _plan_paths(self, topics: list[str], people: list[str]) -> tuple[dict, dict]:
        topic_paths = {t: f"Topics/{safe_filename(t)}.md" for t in topics}
        topic_stems = {Path(p).stem.casefold() for p in topic_paths.values()}
        people_paths = {}
        for p in people:
            stem = safe_filename(p)
            if stem.casefold() in topic_stems or stem.casefold() == "readme":
                stem = f"{stem} (person)"
            people_paths[p] = f"People/{stem}.md"
        return topic_paths, people_paths

    def _usable(self, rel: str) -> bool:
        """False if the user deleted this note (and we remember creating it)."""
        note = self.store.kb_note(rel)
        exists = (self.root / rel).exists()
        if note and not exists and not self.restore:
            if not note["deleted"]:
                self.store.mark_kb_deleted(rel)
            self.result.skipped_deleted.append(rel)
            return False
        if note and note["deleted"] and not self.restore:
            if exists:
                return True  # the user brought it back
            self.result.skipped_deleted.append(rel)
            return False
        return True

    def _write(self, rel: str, title: str, kind: str, name: str, managed: str,
               overview: str | None = None) -> None:
        path = self.root / rel
        existing = path.read_text() if path.exists() else None
        content = merge(existing, title, kind, managed)
        if content is None:
            self.result.skipped_user_owned.append(rel)
            self.store.save_kb_note(rel, kind, name, overview)
            return
        if content != existing:
            write_atomic(path, content)
            self.result.written.append(rel)
        else:
            self.result.unchanged += 1
        self.store.save_kb_note(rel, kind, name, overview)

    # main ----------------------------------------------------------------------------------

    def build(self) -> BuildResult:
        if not self.root.exists():
            config.ensure_private_dir(self.root)
        items = self.store.kept_items()
        pending = {i["id"] for i in self.store.kept_items(pending_kb=True)}
        self.result.items = len(items)

        known_topics = [n["name"] for n in self.store.kb_notes("topic", include_deleted=True)]
        known_people = [n["name"] for n in self.store.kb_notes("person", include_deleted=True)]
        topic_index, people_index = NameIndex(known_topics), NameIndex(known_people)
        # Merges approved with `hearth kb regroup` apply first (see topics.py).
        aliases = self.store.topic_aliases()

        def topic_of(name: str) -> str:
            return topic_index.resolve(aliases.get(canonical(name)) or name)

        by_topic: dict[str, list[dict]] = defaultdict(list)
        by_person: dict[str, list[dict]] = defaultdict(list)
        dirty_topics: set[str] = set()
        for item in items:
            names = [topic_of(t) for t in item["topics"]]
            names = sorted({n for n in names if n}) or [INBOX]
            item["_topics"] = names
            people = [people_index.resolve(p) for p in item["people"]]
            item["_people"] = sorted({p for p in people if p and p.casefold() not in self.self_names})
            for t in names:
                by_topic[t].append(item)
                if item["id"] in pending:
                    dirty_topics.add(t)
            for p in item["_people"]:
                by_person[p].append(item)

        topic_paths, people_paths = self._plan_paths(sorted(by_topic), sorted(by_person))
        live_topics = {t: p for t, p in topic_paths.items() if self._usable(p)}
        live_people = {n: p for n, p in people_paths.items() if self._usable(p)}
        topic_stem = {t: Path(p).stem for t, p in live_topics.items()}
        person_stem = {n: Path(p).stem for n, p in live_people.items()}

        overviews: dict[str, str] = {}
        for topic, rel in live_topics.items():
            note = self.store.kb_note(rel)
            previous = (note or {}).get("overview") or ""
            if topic != INBOX and (topic in dirty_topics or not previous):
                self.progress(f"writing overview: {topic}")
                previous = self._overview(topic, "" if self.fresh else previous,
                                          by_topic[topic]) or previous
                self.result.overviews += 1
            overviews[topic] = previous
            self._write(rel, topic, "topic", topic,
                        self._render_topic(topic, previous, by_topic[topic], topic_stem,
                                           person_stem),
                        overview=previous)

        # Notes we created earlier that no longer have any items: keep the file, empty section.
        for note in self.store.kb_notes("topic") + self.store.kb_notes("person"):
            names = live_topics if note["kind"] == "topic" else live_people
            if note["name"] not in names and (self.root / note["path"]).exists():
                merged_into = topic_of(note["name"]) if note["kind"] == "topic" else ""
                if merged_into and merged_into != note["name"] and merged_into in topic_stem:
                    text = (f"_Merged into {_link(topic_stem[merged_into], merged_into)}. "
                            "Your own notes below are kept._")
                else:
                    text = "_No current items. Hearth will fill this in if new ones appear._"
                self._write(note["path"], note["name"], note["kind"], note["name"], text)

        for person, rel in live_people.items():
            self._write(rel, person, "person", person,
                        self._render_person(person, by_person[person], topic_stem))

        self._write_index(by_topic, by_person, overviews, topic_stem, person_stem,
                          portrait_needed=bool(dirty_topics))
        if pending:
            self.store.mark_in_kb(sorted(pending))
        return self.result

    # rendering -----------------------------------------------------------------------------

    def _overview(self, topic: str, previous: str, items: list[dict]) -> str:
        lines, size = [], 0
        for i in sorted(items, key=lambda i: i["recency"] or 0, reverse=True):
            line = f"- {_date(i['ts'])}: {i['title']}. {i['summary']}"
            if size + len(line) > OVERVIEW_INPUT_CHARS:
                break
            lines.append(line)
            size += len(line)
        prompt = (f"Subject: {topic}\nPrevious overview: {previous or '(none)'}\n"
                  f"Entries (newest first):\n" + "\n".join(lines))
        try:
            return self.writer.compose(OVERVIEW_SYSTEM, prompt)
        except pii.DeniedContent:
            return previous

    def _render_topic(self, topic, overview, items, topic_stem, person_stem) -> str:
        people = Counter(p for i in items for p in i["_people"])
        related = Counter(t for i in items for t in i["_topics"] if t != topic)
        out = []
        if overview:
            out += [f"> {overview}", ""]
        if people:
            links = [_link(person_stem[p], p) for p, _ in people.most_common(12) if p in person_stem]
            if links:
                out.append("**People:** " + ", ".join(links))
        if related:
            links = [_link(topic_stem[t], t) for t, _ in related.most_common(8) if t in topic_stem]
            if links:
                out.append("**Related:** " + ", ".join(links))
        out += ["", "## Timeline", ""]
        ordered = sorted(items, key=lambda i: i["ts"] or 0, reverse=True)
        for i in ordered[:TIMELINE_LIMIT]:
            out.append(f"- {_date(i['ts'])} · **{inline(i['title'])}**: {inline(i['summary'])} "
                       f"_({i['source']})_")
        if len(ordered) > TIMELINE_LIMIT:
            out.append(f"- …and {len(ordered) - TIMELINE_LIMIT} earlier entries")
        out += ["", f"_Updated {_date(time.time())} by Hearth from {len(items)} item(s)._"]
        return "\n".join(out)

    def _render_person(self, person, items, topic_stem) -> str:
        topics = Counter(t for i in items for t in i["_topics"])
        out = []
        links = [_link(topic_stem[t], t) for t, _ in topics.most_common(12) if t in topic_stem]
        if links:
            out.append("**Topics:** " + ", ".join(links))
        out += ["", "## Mentions", ""]
        ordered = sorted(items, key=lambda i: i["ts"] or 0, reverse=True)
        for i in ordered[:TIMELINE_LIMIT]:
            out.append(f"- {_date(i['ts'])} · **{inline(i['title'])}**: {inline(i['summary'])}")
        out += ["", f"_Updated {_date(time.time())} by Hearth from {len(items)} item(s)._"]
        return "\n".join(out)

    def _write_index(self, by_topic, by_person, overviews, topic_stem, person_stem,
                     portrait_needed: bool) -> None:
        rel = "README.md"
        if not self._usable(rel):
            return
        note = self.store.kb_note(rel)
        portrait = (note or {}).get("overview") or ""
        if overviews and (portrait_needed or not portrait):
            ranked = sorted(overviews, key=lambda t: len(by_topic[t]), reverse=True)[:12]
            prompt = "\n".join(f"- {t}: {overviews[t]}" for t in ranked if overviews[t])
            if prompt:
                self.progress("writing portrait")
                try:
                    portrait = self.writer.compose(PORTRAIT_SYSTEM, prompt) or portrait
                except pii.DeniedContent:
                    pass

        out = []
        if portrait:
            out += [f"> {portrait}", ""]
        out += ["## Topics", ""]
        ranked_topics = sorted(topic_stem, key=lambda t: (-len(by_topic[t]), t.casefold()))
        for t in ranked_topics:
            last = max((i["recency"] or 0) for i in by_topic[t])
            out.append(f"- {_link(topic_stem[t], t)}: {len(by_topic[t])} item(s), "
                       f"latest {_date(last)}")
        if person_stem:
            out += ["", "## People", ""]
            for p in sorted(person_stem, key=lambda p: (-len(by_person[p]), p.casefold())):
                out.append(f"- {_link(person_stem[p], p)}: {len(by_person[p])} mention(s)")
        out += ["", f"_Updated {_date(time.time())} by Hearth. Everything here was written "
                    "on this Mac from your own data; edit or delete anything._"]
        self._write(rel, "Hearth Knowledge", "index", "Hearth Knowledge", "\n".join(out),
                    overview=portrait or None)


def build(cfg: config.Config, store: Store, model, *, rebuild: bool = False,
          restore: bool = False, progress=None, root: Path | None = None) -> BuildResult:
    if rebuild:
        store.forget_kb()
    writer = pick_writer(cfg, store, model)
    return Builder(cfg, store, writer, root=root, restore=restore, fresh=rebuild,
                   progress=progress).build()
