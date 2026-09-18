"""`hearth kb regroup`: fold many narrow topics into a few broad themes.

A small model tends to invent a new topic for almost every item. Regrouping asks it, in two
small steps, for 8-25 broad themes and then which theme each existing topic belongs to. The
result is a *proposal* saved to ~/.hearth/regroup.json: nothing changes until the user applies it.

Applying stores the merges as aliases (items are never rewritten), rebuilds the knowledge base,
and moves merged-away topic notes that the user never touched into a hidden `.archive` folder.
Notes the user edited stay in place with a "merged into" link. `reset` undoes all of it.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import config, kb, topics
from .kb import BEGIN_RE, END, INBOX, canonical
from .store import Store
from .triage import _topic

MIN_THEMES, MAX_THEMES = 2, 25
BATCH = 30
THEME_INPUT = 60          # only the biggest topics are shown when choosing themes
ARCHIVE = ".archive"
OTHER = "Other"

THEMES_SYSTEM = f"""\
You organise one person's private knowledge base. You are given its topics, each with how many \
items it holds. Propose between 8 and {MAX_THEMES} broad themes that together cover them: areas \
of the person's life or ongoing projects, 1 to 3 words each (for example "Job Search", \
"College", "Family", "Health", "Home", "Travel", "Side Projects"). Reuse the exact name of a \
large existing topic when it already works as a theme. Never use vague names like "Misc", \
"Other", "General" or "Notes". Return JSON: {{"themes": ["...", "..."]}}"""

ASSIGN_SYSTEM = """\
Assign each topic to exactly one of the given themes: the one it most naturally belongs to. If \
no theme fits at all, use "Other". Copy topic names exactly as given. Return JSON: \
{"assignments": [{"topic": "...", "theme": "..."}]}"""

THEMES_SCHEMA = {
    "type": "object",
    "properties": {"themes": {"type": "array", "items": {"type": "string"},
                              "minItems": MIN_THEMES, "maxItems": MAX_THEMES}},
    "required": ["themes"],
}
ASSIGN_SCHEMA = {
    "type": "object",
    "properties": {
        "assignments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"topic": {"type": "string"}, "theme": {"type": "string"}},
                "required": ["topic", "theme"],
            },
        }
    },
    "required": ["assignments"],
}


class RegroupError(RuntimeError):
    pass


@dataclass
class Proposal:
    themes: list[str]
    mapping: dict[str, str]                 # topic -> theme, only where they differ
    counts: dict[str, int]                  # items per topic when proposed
    created_at: float = field(default_factory=time.time)

    @property
    def before(self) -> int:
        return len(self.counts)

    @property
    def after(self) -> int:
        return len({self.mapping.get(t, t) for t in self.counts})

    def groups(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for topic in self.counts:
            out.setdefault(self.mapping.get(topic, topic), []).append(topic)
        return out


def proposal_path() -> Path:
    return config.data_dir() / "regroup.json"


def save(proposal: Proposal) -> Path:
    path = proposal_path()
    path.write_text(json.dumps(asdict(proposal), indent=2))
    path.chmod(config.FILE_MODE)
    return path


def load() -> Proposal | None:
    path = proposal_path()
    if not path.exists():
        return None
    try:
        return Proposal(**json.loads(path.read_text()))
    except (ValueError, TypeError):
        return None


# --- proposing ------------------------------------------------------------------------------


def _json(raw: str) -> dict:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _salvage_strings(raw: str) -> list[str]:
    """Recover the complete strings from a list that was cut off mid-answer."""
    body = raw.split("[", 1)[1] if "[" in raw else ""
    return re.findall(r'"((?:[^"\\]|\\.)*)"\s*[,\]]', body)


def _themes(model, counts: dict[str, int]) -> list[str]:
    biggest = sorted(counts.items(), key=lambda x: -x[1])[:THEME_INPUT]
    listing = "\n".join(f"- {t} ({n})" for t, n in biggest)
    raw = model.chat_json(THEMES_SYSTEM, f"Topics (the {len(biggest)} largest):\n{listing}",
                          THEMES_SCHEMA, max_tokens=600)
    data = _json(raw)
    found = data.get("themes") if isinstance(data.get("themes"), list) else None
    if found is None:
        found = _salvage_strings(raw or "")
    themes, seen = [], set()
    for raw in found:
        name = _topic(raw)
        if name and canonical(name) not in seen and name.casefold() != OTHER.casefold():
            seen.add(canonical(name))
            themes.append(name)
    return themes[:MAX_THEMES]


def _assign(model, batch: list[str], themes: list[str]) -> dict[str, str]:
    by_key = {canonical(t): t for t in themes}
    batch_by_key = {canonical(t): t for t in batch}
    prompt = ("Themes: " + ", ".join(themes) + f", {OTHER}\n\nTopics:\n"
              + "\n".join(f"- {t}" for t in batch))
    data = _json(model.chat_json(ASSIGN_SYSTEM, prompt, ASSIGN_SCHEMA, max_tokens=1200))
    out: dict[str, str] = {}
    rows = data.get("assignments", [])
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        topic = batch_by_key.get(canonical(str(row.get("topic", ""))))
        theme = by_key.get(canonical(str(row.get("theme", ""))))
        if topic and theme:      # anything invalid, "Other" included, stays as it is
            out[topic] = theme
    return out


def propose(store: Store, model, progress=None) -> Proposal:
    report = progress or (lambda msg: None)
    counts = dict(topics.counts(store))
    counts.pop(INBOX, None)
    if len(counts) < 2:
        raise RegroupError("there are fewer than two topics; nothing to regroup")

    report(f"choosing themes for {len(counts)} topics")
    themes = _themes(model, counts)
    if len(themes) < MIN_THEMES:
        raise RegroupError("the model did not suggest usable themes; try again")

    assigned: dict[str, str] = {}
    names = sorted(counts, key=lambda t: -counts[t])
    for start in range(0, len(names), BATCH):
        report(f"placing topics {start + 1}-{min(start + BATCH, len(names))} of {len(names)}")
        assigned.update(_assign(model, names[start:start + BATCH], themes))

    mapping: dict[str, str] = {}
    for topic in names:
        theme = assigned.get(topic)
        if theme and canonical(theme) != canonical(topic):
            mapping[topic] = theme
        elif not theme and counts[topic] == 1:
            mapping[topic] = INBOX           # a one-item topic nothing fits: fold it away
    return Proposal(themes=themes, mapping=mapping, counts=counts)


# --- applying -------------------------------------------------------------------------------


def _untouched(text: str, title: str, kind: str) -> bool:
    """True if the note is exactly what Hearth wrote: no user edits anywhere outside the
    managed section, so moving it to the archive loses nothing."""
    start = BEGIN_RE.search(text)
    end = text.find(END, start.end()) if start else -1
    if not start or end < 0:
        return False
    managed = text[start.end():end].strip("\n")
    return kb.merge(None, title, kind, managed) == text


def apply(cfg: config.Config, store: Store, proposal: Proposal, model,
          progress=None) -> dict:
    aliases = {canonical(topic): theme for topic, theme in proposal.mapping.items()}
    store.set_topic_aliases(aliases)

    root = cfg.kb_dir
    archived, kept = [], []
    for note in store.kb_notes("topic"):
        target = aliases.get(canonical(note["name"]))
        path = root / note["path"]
        if not target or canonical(target) == canonical(note["name"]) or not path.exists():
            continue
        if _untouched(path.read_text(), note["name"], "topic"):
            dest = root / ARCHIVE / note["path"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(dest))
            archived.append(note["path"])
        else:
            kept.append(note["path"])

    result = kb.build(cfg, store, model, progress=progress)
    return {"merged": len(proposal.mapping), "archived": archived, "kept_with_link": kept,
            "written": len(result.written), "overviews": result.overviews}


def reset(cfg: config.Config, store: Store, model, progress=None) -> dict:
    removed = store.clear_topic_aliases()
    root = cfg.kb_dir
    archive = root / ARCHIVE
    restored = []
    if archive.exists():
        for path in sorted(archive.rglob("*.md")):
            rel = path.relative_to(archive).as_posix()
            dest = root / rel
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(dest))
                restored.append(rel)
    result = kb.build(cfg, store, model, progress=progress)
    return {"aliases_removed": removed, "restored": restored, "written": len(result.written)}


def describe(proposal: Proposal, limit: int = 12) -> list[str]:
    """Human-readable lines for the proposal, largest themes first."""
    lines = []
    groups = proposal.groups()
    ordered = sorted(groups, key=lambda g: -sum(proposal.counts[t] for t in groups[g]))
    for theme in ordered:
        members = groups[theme]
        if len(members) == 1 and members[0] == theme:
            continue
        items = sum(proposal.counts[t] for t in members)
        shown = ", ".join(sorted(members, key=lambda t: -proposal.counts[t])[:limit])
        more = f" …and {len(members) - limit} more" if len(members) > limit else ""
        lines.append(f"{theme}  ({len(members)} topics, {items} items)\n    ← {shown}{more}")
    return lines
