"""Data sources. `build(cfg)` returns the enabled ones, keyed by name."""

from __future__ import annotations

from .. import config
from .base import (AVAILABLE, NEEDS_FDA, NOT_FOUND, Batch, Item, Source, SourceUnavailable,
                   explain, fda_app)
from .files import FilesSource
from .imessage import IMessageSource
from .notes import NotesSource
from .whatsapp import WhatsAppSource

REGISTRY: dict[str, type[Source]] = {
    "files": FilesSource,
    "notes": NotesSource,
    "imessage": IMessageSource,
    "whatsapp": WhatsAppSource,
}

__all__ = [
    "AVAILABLE", "NEEDS_FDA", "NOT_FOUND", "Batch", "Item", "Source", "SourceUnavailable",
    "REGISTRY", "build", "explain", "fda_app", "get",
]


def get(cfg: config.Config, name: str) -> Source:
    return REGISTRY[name](cfg.source(name))


def build(cfg: config.Config, *, include_disabled: bool = False) -> dict[str, Source]:
    return {
        name: get(cfg, name)
        for name in REGISTRY
        if include_disabled or cfg.source(name).enabled
    }
