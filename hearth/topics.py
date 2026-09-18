"""Topic names: how raw topics from triage map onto the knowledge base's topics.

Two layers, applied in order:
  1. aliases: merges the user approved with `hearth kb regroup` ("Interview Prep" → "Job Search");
  2. NameIndex: spelling variants ("Lisbon trips" → "Lisbon Trip").

Items keep the topics triage gave them; merging only changes how they are grouped, so
`hearth kb regroup --reset` can always undo it.
"""

from __future__ import annotations

from collections import Counter
from typing import Callable

from .kb import NameIndex, canonical
from .store import Store

KNOWN_FOR_TRIAGE = 40


def resolver(store: Store) -> Callable[[str], str]:
    aliases = store.topic_aliases()
    known = [n["name"] for n in store.kb_notes("topic", include_deleted=True)]
    index = NameIndex(known)

    def resolve(name: str) -> str:
        return index.resolve(aliases.get(canonical(name)) or name)

    return resolve


def counts(store: Store) -> Counter:
    """How many kept items each (resolved) topic has."""
    resolve = resolver(store)
    total: Counter = Counter()
    for item in store.kept_items():
        for name in {resolve(t) for t in item["topics"]} - {""}:
            total[name] += 1
    return total


def known(store: Store, limit: int = KNOWN_FOR_TRIAGE) -> list[str]:
    """The user's most-used topics, offered to triage so it reuses them."""
    return [name for name, _ in counts(store).most_common(limit)]
