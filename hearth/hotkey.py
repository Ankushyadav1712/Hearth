"""The one key that opens Hearth's panel.

Written here, in Python, and mirrored in the app (Core/HotKey.swift), because the app must be
able to refuse a combination whatever `status.json` says. A tampered status file cannot make
Hearth swallow ⌘C.

What may be registered:
  * a key from KEYS below, nothing else;
  * with at least one of ⌘, ⌥, ⌃ — Shift alone is a capital letter, not a shortcut;
  * not one of REFUSED, which macOS or muscle memory has already spoken for;
  * not ⌥ and a letter, which types a character (⌥c is ç) rather than acting as a shortcut.

The app registers it with Carbon's RegisterEventHotKey, which is handed one event — "your
combination was pressed" — and never the key stream, so it needs no macOS permission.
"""

from __future__ import annotations

# Virtual key codes (Carbon's kVK_* in HIToolbox/Events.h): the keys worth putting a panel on.
KEYS: dict[str, int] = {
    "space": 49, "return": 36, "tab": 48, "escape": 53, "delete": 51,
    "up": 126, "down": 125, "left": 123, "right": 124,
    "a": 0, "b": 11, "c": 8, "d": 2, "e": 14, "f": 3, "g": 5, "h": 4, "i": 34, "j": 38,
    "k": 40, "l": 37, "m": 46, "n": 45, "o": 31, "p": 35, "q": 12, "r": 15, "s": 1,
    "t": 17, "u": 32, "v": 9, "w": 13, "x": 7, "y": 16, "z": 6,
    "0": 29, "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28, "9": 25,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
    "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    "comma": 43, "period": 47, "slash": 44, "semicolon": 41, "quote": 39,
    "backslash": 42, "grave": 50, "minus": 27, "equal": 24,
    "leftbracket": 33, "rightbracket": 30,
}

# Carbon modifier masks (cmdKey, optionKey, controlKey, shiftKey).
MODIFIERS: dict[str, int] = {"cmd": 256, "alt": 2048, "ctrl": 4096, "shift": 512}
ALIASES = {"command": "cmd", "option": "alt", "opt": "alt", "control": "ctrl"}
# At least one of these: a panel on Shift-something would eat a capital letter.
REAL = ("cmd", "alt", "ctrl")

# Combinations Hearth will not take, whatever the config says. macOS itself uses some; the
# others are the ones a person's hands do without thinking, and losing them is worse than
# having no panel at all.
REFUSED = {
    ("cmd", "space"), ("cmd", "tab"), ("cmd", "q"), ("cmd", "w"), ("cmd", "c"), ("cmd", "v"),
    ("cmd", "x"), ("cmd", "z"), ("cmd", "a"), ("cmd", "s"), ("cmd", "f"), ("cmd", "n"),
    ("cmd", "t"), ("cmd", "p"), ("cmd", "escape"), ("cmd", "return"), ("cmd", "delete"),
    ("cmd", "shift", "3"), ("cmd", "shift", "4"), ("cmd", "shift", "5"), ("cmd", "ctrl", "q"),
}
SHOWN = {"cmd": "⌘", "alt": "⌥", "ctrl": "⌃", "shift": "⇧"}


class BadKey(ValueError):
    """The combination cannot be used, and why."""


def parse(combo: str) -> dict:
    """"cmd-shift-space" → what the app needs to register it, or BadKey saying why not.

    Returned: the key code, the Carbon modifier mask, and the combination written out for a
    person (⌘⇧Space). The app checks all of this again against its own copy of the table.
    """
    parts = [ALIASES.get(p, p) for p in str(combo).strip().casefold().replace("+", "-").split("-")
             if p]
    if not parts:
        raise BadKey("say which key, e.g. cmd-shift-space")
    *pressed, key = parts
    if key in MODIFIERS:
        raise BadKey(f"{combo!r} is only modifier keys: add a key, e.g. cmd-shift-space")
    if key not in KEYS:
        raise BadKey(f"Hearth doesn't know the key {key!r}; try one of: "
                     "space, return, a-z, 0-9, f1-f12")
    unknown = [p for p in pressed if p not in MODIFIERS]
    if unknown:
        raise BadKey(f"{unknown[0]!r} isn't ⌘, ⌥, ⌃ or ⇧")
    held = set(pressed)
    if not held & set(REAL):
        raise BadKey("hold ⌘, ⌥ or ⌃ as well: Shift on its own is a capital letter")
    if tuple(sorted(held)) + (key,) in {tuple(sorted(c[:-1])) + (c[-1],) for c in REFUSED}:
        raise BadKey(f"{written(held, key)} belongs to macOS or to your hands; choose another")
    if held == {"alt"} and key.isalpha() and len(key) == 1:
        raise BadKey(f"⌥{key.upper()} types a character rather than acting as a shortcut; "
                     "add ⌘ or ⌃")
    return {"keycode": KEYS[key], "modifiers": sum(MODIFIERS[m] for m in held),
            "text": written(held, key)}


def written(held, key: str) -> str:
    """How the combination is shown to a person: ⌘⇧Space, in the order Apple writes them."""
    order = [SHOWN[m] for m in ("ctrl", "alt", "shift", "cmd") if m in held]
    name = key.upper() if len(key) == 1 else key.capitalize()
    return "".join(order) + name
