"""The ingest pipeline: read new items from each enabled source, triage them locally, store the
redacted results.

A source's cursor only advances after its whole batch was processed. If a run stops early
(item limit, Ctrl-C, Ollama failure), the batch is re-read next time and already-processed items
are skipped by content hash, so nothing is lost and nothing is judged twice.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from . import config, pii, sources, topics, triage
from .llm import LocalLLMError
from .store import Store

Progress = Callable[[str, sources.Item | None, triage.Outcome | None], None]


@dataclass
class IngestResult:
    counters: Counter
    errors: dict[str, str]
    stopped_early: bool
    model_down: bool = False      # the local model failed: later steps must not run
    sources_ok: int = 0           # sources that were read successfully
    notes: dict[str, list[str]] = field(default_factory=dict)   # per source; counts only

    @property
    def status(self) -> str:
        if self.model_down:
            return "model-down"
        if self.errors:
            # "failed" only when nothing could be read at all; one blocked source among
            # several working ones is a partial run, even if there was nothing new.
            return "partial" if self.sources_ok else "failed"
        return "stopped" if self.stopped_early else "ok"


def ingest(
    cfg: config.Config,
    store: Store,
    model: triage.JsonModel,
    *,
    only: list[str] | None = None,
    limit: int | None = None,
    progress: Progress | None = None,
    source_map: dict[str, sources.Source] | None = None,
) -> IngestResult:
    redactor = pii.Redactor(cfg.privacy.deny_terms)
    counters: Counter = Counter()
    errors: dict[str, str] = {}
    notes: dict[str, list[str]] = {}
    stopped = False
    run_id = store.start_run()
    report = progress or (lambda *a: None)

    enabled = source_map if source_map is not None else sources.build(cfg)
    # Existing topics are offered to triage so it groups new items instead of inventing a
    # fresh topic for each one; new topics join the list as they appear.
    known_topics = topics.known(store)
    model_down = False
    sources_ok = 0
    try:
        for name, src in enabled.items():
            if only and name not in only:
                continue
            if model_down or stopped:
                break
            cursor = store.get_pointer(name)        # Hearth's own database: errors surface
            try:
                batch = src.read(cursor)
            except sources.SourceUnavailable as e:
                errors[name] = sources.explain(e)
                report(f"{name}: skipped — {errors[name]}", None, None)
                continue
            except LocalLLMError as e:
                # A source that uses the local model while reading (images: descriptions)
                # found it down. Its cursor stays put, and nothing later can work either.
                errors[name] = str(e)
                model_down = True
                break
            except (sqlite3.ProgrammingError, sqlite3.InterfaceError):
                raise                                # a bug in Hearth, not a bad app database
            except (sqlite3.DatabaseError, OSError, OverflowError, UnicodeError) as e:
                # An app database we couldn't make sense of. Only the error type is kept:
                # messages from sqlite and friends can quote the row's own text.
                errors[name] = f"could not be read ({type(e).__name__})"
                report(f"{name}: skipped — {errors[name]}", None, None)
                continue
            sources_ok += 1
            if batch.notes:
                notes[name] = list(batch.notes)
            if batch.gone and (forgotten := forget(store, name, batch.gone)):
                counters[f"{name}.forgotten"] += forgotten
                notes.setdefault(name, []).append(
                    f"{forgotten} item(s) that are gone (cancelled, or in a calendar you now "
                    "skip) were removed from Hearth.")
            counters[f"{name}.read"] += len(batch.items)
            report(f"{name}: {len(batch.items)} item(s) to check", None, None)

            finished = True
            for item in batch.items:
                if store.seen_hash(item.source, item.key) == item.content_hash:
                    counters["unchanged"] += 1
                    store.refresh_ts(item.source, item.key, item.ts)
                    continue
                if limit is not None and counters["processed"] >= limit:
                    finished = False
                    stopped = True
                    break
                if not sources.sane_ts(item.ts):
                    counters["unusable"] += 1        # a corrupt date: skip just this item
                    continue
                try:
                    outcome = triage.triage(item, model, redactor, cfg.profile.names,
                                            known_topics)
                except LocalLLMError as e:
                    errors[name] = str(e)
                    finished = False
                    model_down = True
                    break
                store.upsert_item(
                    source=item.source,
                    source_key=item.key,
                    content_hash=item.content_hash,
                    verdict=outcome.verdict,
                    title=outcome.title,
                    summary=outcome.summary,
                    topics=outcome.topics,
                    people=outcome.people,
                    ts=item.ts,
                )
                for topic in outcome.topics:
                    if topic not in known_topics and len(known_topics) < topics.KNOWN_FOR_TRIAGE:
                        known_topics.append(topic)
                counters["processed"] += 1
                counters[f"{name}.new"] += 1
                counters[outcome.verdict] += 1
                report(name, item, outcome)
            if finished and batch.cursor is not None:
                store.set_pointer(name, batch.cursor)
    except KeyboardInterrupt:
        stopped = True
        raise
    finally:
        result = IngestResult(counters, errors, stopped, model_down, sources_ok, notes)
        # Keep the reasons with the run, so "errors: 1" is never a mystery afterwards.
        store.finish_run(run_id, result.status,
                         {**counters, "errors": len(errors), "problems": errors,
                          **({"notes": notes} if notes else {})})
    return result


def forget(store: Store, name: str, keys: list[str]) -> int:
    """Remove the stored items a source says are gone, with what was built from them: pending
    cards that cite them expire, and the overviews of the topics they belonged to (and the
    index portrait) are written afresh from what's left at the next knowledge-base build.
    Returns how many items were removed."""
    rows = store.items_by_keys(name, list(keys))
    if not rows:
        return 0
    resolve = topics.resolver(store)
    touched = {resolve(t) for row in rows if row["verdict"] == "keep" for t in row["topics"]}
    touched.discard("")
    store.remove_items([row["id"] for row in rows])
    store.expire_cards_citing([f"{name}:{row['id']}" for row in rows])
    if touched:
        store.clear_overviews(touched)
    return len(rows)


SOURCE_LABELS = {"files": "files", "notes": "Apple Notes", "imessage": "iMessage",
                 "whatsapp": "WhatsApp", "calendar": "Calendar", "reminders": "Reminders",
                 "mail": "Mail", "images": "images"}


def summarize(result: IngestResult, cfg: config.Config) -> list[str]:
    """Plain-language lines about a run: what was new, what's up to date, what isn't set up.

    Counts and source names only; never content.
    """
    c = result.counters
    lines: list[str] = []
    if c["processed"]:
        lines.append(f"Read {c['processed']} new item(s): kept {c['keep']}, junk {c['junk']}, "
                     f"sensitive {c['sensitive']}.")
    elif not result.errors:
        lines.append("Nothing new since the last run.")

    # A source is up to date when it was read successfully and had nothing new in it.
    up_to_date = [SOURCE_LABELS.get(name, name) for name in
                  sorted(k.removesuffix(".read") for k in c if k.endswith(".read"))
                  if not c[f"{name}.new"]]
    if up_to_date and not c["processed"]:
        lines.append("Up to date: " + ", ".join(up_to_date) + ".")

    for name in ("imessage", "whatsapp"):
        source = cfg.source(name)
        if source.enabled and not source.include_chats:
            lines.append(f"{SOURCE_LABELS[name]}: no chats selected yet. Pick them with "
                         f"`hearth sources chats {name}` and add them to include_chats.")
    for name, reason in result.errors.items():
        lines.append(f"{SOURCE_LABELS.get(name, name)}: {reason}")
    for name, notes in result.notes.items():
        lines += [f"{SOURCE_LABELS.get(name, name)}: {note}" for note in notes]
    if result.stopped_early:
        lines.append("Stopped at the item limit; run again to continue.")
    return lines

