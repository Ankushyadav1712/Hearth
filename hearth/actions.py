"""The action sandbox: the only things Hearth can ever do, and how they are checked.

Design rules, all enforced here rather than in a prompt:
  * A model may only name an action from ACTIONS and supply parameters. It never supplies
    commands, scripts, paths outside the knowledge base, or shell strings.
  * Parameters are validated against a declared schema before anything runs; anything unknown,
    malformed or out of range is rejected.
  * AppleScript receives user/model text only as `argv` arguments, never by string
    interpolation, so text cannot become code.
  * Every action is draft-only: it can create a reminder, a calendar event, a Mail draft, a
    note, open a link or copy text. Nothing is ever sent, paid, deleted or overwritten.
  * Actions run only when the user fires a card, one at a time, and are written to the audit
    log.
"""

from __future__ import annotations

import bisect
import datetime
import ipaddress
import re
import subprocess
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import idna

from . import config

TIMEOUT = 30
# Logged by every script as soon as the app has answered once: after that, a refusal or an
# error can no longer mean "nothing happened".
REACHED = "hearth:reached"
MAX_TEXT = 4000
MAX_LIST = 10


class ActionError(ValueError):
    """Invalid parameters, or an action that could not be carried out."""


class Blocked(ActionError):
    """macOS wouldn't let this Hearth control the app (Reminders, Calendar, Mail), before it
    had done anything. The card is left exactly as it was: Automation permission belongs to
    whatever started Hearth, so the same card usually runs from a terminal, where that
    permission is the terminal's."""


class Uncertain(ActionError):
    """It may have run: the app answered once and then something went wrong, or it never
    answered at all (a timeout). The card is marked failed, and putting it back asks first,
    because the reminder, event or draft may already be there."""


# --- parameter schema -----------------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    name: str
    kind: str                    # text | lines | email_list | url | datetime | filename | number
    required: bool = False
    max_len: int = 200
    help: str = ""


# What a card may contain is what the user can see: every character that stays either draws
# something or changes how the one next to it draws. Removed:
#   - every format character (category Cf): bidi overrides and isolates (which can reverse a
#     file name or a link), zero-width spaces, word joiners, BOM, soft hyphens, interlinear
#     annotations, and the invisible "tag" characters that can smuggle a whole hidden sentence
#     into a clipboard or a draft;
#   - controls (C0 and C1), surrogates, private use. Tabs become spaces and other line breaks
#     (CR, VT, FF, NEL, U+2028/2029) become newlines, so "17<tab>250.00" doesn't turn into
#     "17250.00". Unusual spaces (no-break, thin, hair...) become plain spaces;
#   - characters that draw nothing: Hangul fillers, the blank Braille pattern, the combining
#     grapheme joiner, Khmer inherent vowels, the Khitan filler, the object replacement
#     character;
#   - code points with no character assigned yet (they render as nothing), and the whole
#     U+E0000-E0FFF block (tags, the supplementary variation selectors and the unassigned
#     code points between them);
#   - variation selectors, except U+FE0E/U+FE0F right after an emoji (❤️, or a keycap like
#     1️⃣), where they switch between the emoji and the text look. Anywhere else they draw
#     nothing, so one after every letter or digit would be a hidden message; the same goes
#     for Mongolian variant selectors outside Mongolian letters;
#   - the joiners U+200C/U+200D, except where they change the drawing: inside an emoji
#     sequence (👨‍👩‍👧), next to a virama in Indic and other Brahmic scripts (the half form
#     in नमस्‍ते), and between the letters of scripts that join, like Arabic and Persian.
# Look-alike letters (Cyrillic а for Latin a) are real, visible characters and stay; where one
# would matter, in links and addresses, it is shown for what it is or refused.
_JOINERS = frozenset("\u200c\u200d")
_BLANK = frozenset("\u115f\u1160\u3164\uffa0\u2800\u034f\u17b4\u17b5\ufffc\U00016fe4")
_DROP_CATEGORIES = frozenset({"Cf", "Cc", "Cs", "Co", "Cn", "Zl", "Zp"})
_MONGOLIAN_FVS = frozenset("\u180b\u180c\u180d\u180f")
_NEWLINES = frozenset("\r\x0b\x0c\x85\u2028\u2029")
_EMOJI_SELECTORS = frozenset("\ufe0e\ufe0f")
_KEYCAP = "\u20e3"
_SKIN_TONES = ("\U0001f3fb", "\U0001f3ff")

# Unicode's Extended_Pictographic property (emoji-data.txt, Unicode 17), which Python's
# unicodedata doesn't carry. Every emoji that can take a selector or sit in a ZWJ sequence is
# in it.
_PICTOGRAPHIC_RANGES = (
    "a9 ae 203c 2049 2122 2139 2194-2199 21a9-21aa 231a-231b 2328 23cf 23e9-23f3 "
    "23f8-23fa 24c2 25aa-25ab 25b6 25c0 25fb-25fe 2600-2604 260e 2611 2614-2615 2618 261d "
    "2620 2622-2623 2626 262a 262e-262f 2638-263a 2640 2642 2648-2653 265f-2660 2663 "
    "2665-2666 2668 267b 267e-267f 2692-2697 2699 269b-269c 26a0-26a1 26a7 26aa-26ab "
    "26b0-26b1 26bd-26be 26c4-26c5 26c8 26ce-26cf 26d1 26d3-26d4 26e9-26ea 26f0-26f5 "
    "26f7-26fa 26fd 2702 2705 2708-270d 270f 2712 2714 2716 271d 2721 2728 2733-2734 2744 "
    "2747 274c 274e 2753-2755 2757 2763-2764 2795-2797 27a1 27b0 27bf 2934-2935 2b05-2b07 "
    "2b1b-2b1c 2b50 2b55 3030 303d 3297 3299 1f004 1f02c-1f02f 1f094-1f09f 1f0af-1f0b0 "
    "1f0c0 1f0cf-1f0d0 1f0f6-1f0ff 1f170-1f171 1f17e-1f17f 1f18e 1f191-1f19a 1f1ae-1f1e5 "
    "1f201-1f20f 1f21a 1f22f 1f232-1f23a 1f23c-1f23f 1f249-1f25f 1f266-1f321 1f324-1f393 "
    "1f396-1f397 1f399-1f39b 1f39e-1f3f0 1f3f3-1f3f5 1f3f7-1f3fa 1f400-1f4fd 1f4ff-1f53d "
    "1f549-1f54e 1f550-1f567 1f56f-1f570 1f573-1f57a 1f587 1f58a-1f58d 1f590 1f595-1f596 "
    "1f5a4-1f5a5 1f5a8 1f5b1-1f5b2 1f5bc 1f5c2-1f5c4 1f5d1-1f5d3 1f5dc-1f5de 1f5e1 1f5e3 "
    "1f5e8 1f5ef 1f5f3 1f5fa-1f64f 1f680-1f6c5 1f6cb-1f6d2 1f6d5-1f6e5 1f6e9 1f6eb-1f6f0 "
    "1f6f3-1f6ff 1f7da-1f7ff 1f80c-1f80f 1f848-1f84f 1f85a-1f85f 1f888-1f88f 1f8ae-1f8af "
    "1f8bc-1f8bf 1f8c2-1f8cf 1f8d9-1f8ff 1f90c-1f93a 1f93c-1f945 1f947-1f9ff 1fa58-1fa5f "
    "1fa6e-1faff 1fc00-1fffd "
)
_PICTOGRAPHIC = tuple(
    (int(a, 16), int(b or a, 16))
    for a, _, b in (r.partition("-") for r in "".join(_PICTOGRAPHIC_RANGES).split()))
_PICTOGRAPHIC_STARTS = tuple(a for a, _ in _PICTOGRAPHIC)

# Scripts whose letters join each other, where a joiner forces or breaks a join (Arabic,
# Syriac, N'Ko, Mandaic, Mongolian, Phags-pa, Adlam and the historic cursive scripts).
_JOINING_SCRIPTS = (
    (0x0600, 0x08FF), (0x1800, 0x18AF), (0xA840, 0xA877), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF),
    (0x10AC0, 0x10AFF), (0x10B80, 0x10BAF), (0x10D00, 0x10D3F), (0x10EC0, 0x10EFF),
    (0x10F30, 0x10FAF), (0x11660, 0x1167F), (0x1E900, 0x1E95F),
)


def clean_text(value: str) -> str:
    """Text as it will be shown and used, with nothing in it the user can't see. Never raises."""
    kept: list[str] = []
    for c in value.replace("\r\n", "\n"):
        if c in _NEWLINES:
            c = "\n"
        elif c == "\t" or (unicodedata.category(c) == "Zs" and c != "\u3000"):
            c = " "                              # the ideographic space is wide: it shows
        if c in _BLANK or "\U000e0000" <= c <= "\U000e0fff":
            continue
        if unicodedata.category(c) in _DROP_CATEGORIES and c != "\n" and c not in _JOINERS:
            continue
        kept.append(c)
    out: list[str] = []
    for i, c in enumerate(kept):
        prev = out[-1] if out else ""
        if "\ufe00" <= c <= "\ufe0f" and not _selects(prev, c, kept[i + 1:i + 2]):
            continue
        if c in _MONGOLIAN_FVS and not "\u1820" <= prev <= "\u18aa":
            continue
        out.append(c)
    return "".join(c for i, c in enumerate(out)
                   if c not in _JOINERS or (0 < i < len(out) - 1
                                            and _joins(out[i - 1], c, out[i + 1])))


def _pictographic(c: str) -> bool:
    cp = ord(c)
    i = bisect.bisect_right(_PICTOGRAPHIC_STARTS, cp) - 1
    return i >= 0 and cp <= _PICTOGRAPHIC[i][1]


def _selects(prev: str, selector: str, after: list[str]) -> bool:
    """Does this variation selector change how `prev` looks? Only the emoji/text pair does, and
    only on an emoji; on a digit, # or * only as part of a keycap."""
    if selector not in _EMOJI_SELECTORS or not prev:
        return False
    if prev in "0123456789#*":
        return after == [_KEYCAP]
    return _pictographic(prev)


def _joins(prev: str, joiner: str, nxt: str) -> bool:
    """Does this joiner, between `prev` and `nxt`, change what is drawn?"""
    if prev in _JOINERS or nxt in _JOINERS or prev.isspace() or nxt.isspace():
        return False
    if joiner == "\u200d" and _pictographic(nxt) and (
            _pictographic(prev) or prev == "\ufe0f" or _SKIN_TONES[0] <= prev <= _SKIN_TONES[1]):
        return True                                               # 👨‍👩‍👧, 🏳️‍🌈, 👩🏽‍💻
    if unicodedata.combining(prev) == 9 or unicodedata.combining(nxt) == 9:
        return unicodedata.category(prev)[0] in "LM" and unicodedata.category(nxt)[0] in "LM"
    return _joining_script(prev) and _joining_script(nxt)


def _joining_script(c: str) -> bool:
    cp = ord(c)
    return (unicodedata.category(c)[0] in "LM"
            and any(a <= cp <= b for a, b in _JOINING_SCRIPTS))


def _text(value, max_len: int) -> str:
    if not isinstance(value, str):
        raise ActionError("expected text")
    cleaned = clean_text(value).strip()
    if not cleaned:
        raise ActionError("empty value")
    if len(cleaned) > max_len:
        raise ActionError(f"longer than {max_len} characters")
    return cleaned


EMAIL_RE = re.compile(r"\A[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\Z")
# ASCII digits only: \d would also accept, say, Bengali ৪ (four), which looks like 8.
DATETIME_RE = re.compile(r"\A([0-9]{4})-([0-9]{2})-([0-9]{2})(?:[ T]([0-9]{2}):([0-9]{2}))?\Z")


def parse_datetime(value: str) -> tuple[int, int, int, int, int]:
    m = DATETIME_RE.match(value.strip() if isinstance(value, str) else "")
    if not m:
        raise ActionError("expected a date like 2026-10-05 or 2026-10-05 19:30")
    y, mo, d = int(m[1]), int(m[2]), int(m[3])
    hh, mm = int(m[4] or 9), int(m[5] or 0)
    try:
        datetime.datetime(y, mo, d, hh, mm)     # the 31st of February isn't a real date
    except ValueError as e:
        raise ActionError("not a real date") from e
    if y < 2000:
        raise ActionError("not a real date")
    return y, mo, d, hh, mm


def _validate_field(f: Field, value):
    if f.kind == "text":
        return _text(value, f.max_len)
    if f.kind == "lines":
        return _text(value, max(f.max_len, MAX_TEXT))
    if f.kind == "email_list":
        values = value if isinstance(value, list) else [value]
        if not values or len(values) > MAX_LIST:
            raise ActionError(f"expected 1-{MAX_LIST} addresses")
        out = []
        for v in values:
            address = _text(v, 254)
            if not EMAIL_RE.match(address):
                raise ActionError(f"not an email address: {address[:40]}")
            out.append(address)
        return out
    if f.kind == "url":
        url = _text(value, 2000)
        if not url.lower().startswith("https://"):
            raise ActionError("only https:// links are allowed")
        if re.search(r"[\s<>\"'\\]", url):
            raise ActionError("link contains invalid characters")
        return _ascii_host(url)
    if f.kind == "datetime":
        # Stored and shown in full, so a date alone reads as the 09:00 it will run at.
        return "%04d-%02d-%02d %02d:%02d" % parse_datetime(value)
    if f.kind == "number":
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            raise ActionError("expected a whole number") from None
        if not 1 <= number <= 1440:
            raise ActionError("expected a number of minutes between 1 and 1440")
        return str(number)
    if f.kind == "filename":
        name = _text(value, 80)
        if name != Path(name).name or name.startswith(".") or "/" in name or "\\" in name:
            raise ActionError("must be a plain file name")
        return name if name.endswith(".md") else f"{name}.md"
    raise ActionError(f"unknown field kind {f.kind}")  # pragma: no cover - programming error


def _ascii_host(url: str) -> str:
    """The link with its host in the form the browser will actually visit: a lookalike like
    "аpple.com" (Cyrillic а) becomes xn--pple-43d.com, so it can't pass for apple.com."""
    try:
        parts = urlsplit(url)
        port = parts.port
        # The host as written: Python's own lower-casing turns a capital Σ before a hyphen
        # into ς, where browsers use σ, a different domain. UTS #46 does the case mapping.
        hostinfo = parts.netloc.rpartition("@")[2]
        host = parts.hostname if hostinfo.startswith("[") else hostinfo.partition(":")[0]
    except ValueError:
        raise ActionError("not a valid link") from None
    if not host:
        raise ActionError("the link has no host")
    if parts.username is not None or parts.password is not None:
        # https://apple.com@evil.example goes to evil.example.
        raise ActionError("links with a user name in them aren't allowed")
    if "%" in parts.netloc:
        # A browser decodes %2E to "." and %D0%B0 to "а": the host shown would not be the host
        # visited.
        raise ActionError("links with an encoded host aren't allowed")
    ascii_host = _plain_host(host)
    netloc = ascii_host + (f":{port}" if port is not None else "")
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, parts.fragment))


def _plain_host(host: str) -> str:
    """The host as a browser resolves it: a name in lower-case punycode, a dotted IPv4 address
    or a bracketed IPv6 one. Names are mapped the way browsers map them (UTS #46, the current
    IDNA rules: faß.de stays xn--fa-hia.de, it doesn't become fass.de), and only then checked,
    so full-width or other variant characters can't turn into something else later. Other
    number forms (2130706433, 0x7f.1, 010.0.0.1) are refused: browsers read them as addresses
    that look nothing like what is written."""
    if ":" in host:
        try:
            return f"[{ipaddress.IPv6Address(host).compressed}]"
        except ValueError:
            raise ActionError("the link's host isn't a valid address") from None
    try:
        mapped = idna.encode(host, uts46=True, std3_rules=True,
                             transitional=False).decode("ascii").lower()
    except (idna.IDNAError, UnicodeError, ValueError):
        raise ActionError("the link's host isn't a valid name") from None
    # The trailing dot is taken off after mapping: a full-width "。" becomes "." only then.
    name, dot = (mapped[:-1], ".") if mapped.endswith(".") else (mapped, "")
    if not name or "%" in name:
        raise ActionError("the link's host isn't a valid name")
    last = name.rsplit(".", 1)[-1]
    if last.isdigit() or last.startswith("0x"):
        try:
            return str(ipaddress.IPv4Address(name))
        except ValueError:
            raise ActionError("the link's host isn't a plain IP address or name") from None
    return name + dot


def link_host(url: str) -> str | None:
    """The host a link goes to, as the browser will see it (None if it isn't a valid link)."""
    try:
        return _plain_host(urlsplit(_ascii_host(url)).hostname or "")
    except (ActionError, ValueError):
        return None


# --- actions --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Action:
    name: str
    summary: str
    fields: tuple[Field, ...]
    run: Callable[["Runner", dict], str]
    preview: Callable[[dict], list[str]]

    def validate(self, params) -> dict:
        if not isinstance(params, dict):
            raise ActionError("parameters must be an object")
        known = {f.name for f in self.fields}
        unknown = set(params) - known
        if unknown:
            raise ActionError(f"unknown parameter(s): {', '.join(sorted(unknown))}")
        cleaned = {}
        for f in self.fields:
            if f.name not in params or params[f.name] in (None, "", []):
                if f.required:
                    raise ActionError(f"missing {f.name}")
                continue
            try:
                cleaned[f.name] = _validate_field(f, params[f.name])
            except ActionError as e:
                raise ActionError(f"{f.name}: {e}") from e
        return cleaned


class Runner:
    """Runs the side effects. Injectable so tests never touch real apps."""

    def __init__(self, kb_dir: Path | None = None, dry_run: bool = False,
                 email: str = "mail", gmail_account: str = "", interactive: bool = False):
        self.kb_dir = kb_dir
        self.dry_run = dry_run
        self.email = email
        self.gmail_account = gmail_account
        # True when a person is at a terminal: what to do about a permission differs there.
        self.interactive = interactive

    @classmethod
    def from_config(cls, cfg: config.Config, dry_run: bool = False,
                    interactive: bool = False) -> "Runner":
        return cls(kb_dir=cfg.kb_dir, dry_run=dry_run, email=cfg.actions.email,
                   gmail_account=cfg.actions.gmail_account, interactive=interactive)

    def osascript(self, script: str, args: list[str], app: str = "the app") -> str:
        if self.dry_run:
            return "dry run: not executed"
        try:
            proc = subprocess.run(["/usr/bin/osascript", "-", *args], input=script,
                                  capture_output=True, text=True, timeout=TIMEOUT)
        except FileNotFoundError as e:  # pragma: no cover - macOS only
            raise ActionError("osascript not available (macOS only)") from e
        except subprocess.TimeoutExpired as e:
            raise Uncertain("the app did not respond") from e
        if proc.returncode != 0:
            message, kind = _apple_error(proc.stderr, app, interactive=self.interactive)
            raise {"blocked": Blocked, "uncertain": Uncertain}.get(kind, ActionError)(message)
        return proc.stdout.strip()

    # The errors below say what failed in fixed words: an exception's own text would carry the
    # link, the copied text or the note's name into whatever logs it.

    def open_url(self, url: str) -> str:
        if self.dry_run:
            return "dry run: not opened"
        try:
            subprocess.run(["/usr/bin/open", url], check=False, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            # `open` hands the link to macOS and waits: the page may be up already, so this is
            # the same "may have run" as an app that never answered, not a plain failure.
            raise Uncertain("the browser did not respond") from None
        except OSError as e:
            raise ActionError(f"couldn't open the link ({type(e).__name__})") from None
        return "opened in your browser"

    def clipboard(self, text: str) -> str:
        if self.dry_run:
            return "dry run: not copied"
        try:
            subprocess.run(["/usr/bin/pbcopy"], input=text, text=True, check=False,
                           timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Uncertain("the clipboard did not respond") from None
        except OSError as e:
            raise ActionError(f"couldn't copy ({type(e).__name__})") from None
        return "copied to the clipboard"

    def write_note(self, name: str, body: str) -> str:
        root = (self.kb_dir or config.load().kb_dir) / "Drafts"
        path = root / name
        if path.resolve().parent != root.resolve():
            raise ActionError("note path escapes the Drafts folder")
        if self.dry_run:
            return f"dry run: would write {path}"
        try:
            root.mkdir(parents=True, exist_ok=True)
            if path.exists():  # never overwrite
                path = root / f"{path.stem} ({int(time.time())}).md"
            path.write_text(body)
            path.chmod(config.FILE_MODE)
        except OSError as e:
            raise ActionError(f"couldn't write the note in {root.parent} "
                              f"({type(e).__name__})") from None
        return f"saved {path}"


# macOS refusing the Automation permission, by error code (and the words it uses when there is
# no code). Never by loose words: an app quotes the card's own text back in its errors.
DENIED = re.compile(r"\(-174[34]\)|\(-1719\)|not authorized to send apple events", re.I)


def _apple_error(stderr: str, app: str = "the app",
                 interactive: bool = False) -> tuple[str, str]:
    """What to tell the user, and what kind of failure it was:

    blocked    macOS refused before the app had done anything: nothing ran.
    uncertain  the app had answered: whatever failed next, something may already be there.
    failed     it never got that far, and it wasn't a refusal (the app wouldn't start...).
    """
    import os

    from .sources.base import fda_app

    # Said by every script as soon as the app answers; only before that can nothing have run.
    reached = any(line.strip() == REACHED for line in (stderr or "").splitlines())
    text = " ".join(line for line in (stderr or "").splitlines()
                    if line.strip() != REACHED).strip()
    text = " ".join(text.split())
    if DENIED.search(text) and not reached:
        # Permission belongs to whatever started Hearth: a terminal, or under launchd (the
        # nightly job, the menu bar's helper) the Python app itself. macOS often won't even
        # offer the choice for the latter: there is then nothing to switch on in Settings, and
        # the way through is a terminal, whose own permission covers it.
        if interactive:
            who = fda_app() if os.environ.get("TERM_PROGRAM") else \
                "the terminal app you ran this from"
            return (f"macOS blocked this. Allow {who} to control {app} in System Settings "
                    "→ Privacy & Security → Automation, then try again.", "blocked")
        return (f"macOS won't let Hearth's background helper control {app}. Run this one in a "
                "terminal instead, where your terminal's own permission covers it "
                f"(or allow {fda_app()} under System Settings → Privacy & Security → "
                "Automation, if it's listed there).", "blocked")
    if reached:
        # It had answered once, so something may have been made before it stopped.
        return (f"{app} stopped part-way, so check it before trying again "
                f"({text[:120] or 'no reason given'})", "uncertain")
    return (text[:200] or "the app reported an error", "failed")


REMINDER_SCRIPT = """
on run argv
    set theTitle to item 1 of argv
    set theNotes to item 2 of argv
    set hasDue to item 3 of argv
    tell application "Reminders"
        set _reached to name       -- the first Apple Event: macOS decides here
        log "hearth:reached"      -- from here on, something may have happened
        set newReminder to make new reminder with properties {name:theTitle}
        if theNotes is not "" then set body of newReminder to theNotes
        if hasDue is "1" then
            set theDate to current date
            set day of theDate to 1
            set year of theDate to (item 4 of argv as integer)
            set month of theDate to (item 5 of argv as integer)
            set day of theDate to (item 6 of argv as integer)
            set hours of theDate to (item 7 of argv as integer)
            set minutes of theDate to (item 8 of argv as integer)
            set seconds of theDate to 0
            set due date of newReminder to theDate
        end if
    end tell
    return "created"
end run
"""

EVENT_SCRIPT = """
on run argv
    set theTitle to item 1 of argv
    set theNotes to item 2 of argv
    set startDate to current date
    set day of startDate to 1
    set year of startDate to (item 3 of argv as integer)
    set month of startDate to (item 4 of argv as integer)
    set day of startDate to (item 5 of argv as integer)
    set hours of startDate to (item 6 of argv as integer)
    set minutes of startDate to (item 7 of argv as integer)
    set seconds of startDate to 0
    set endDate to startDate + (item 8 of argv as integer) * minutes
    tell application "Calendar"
        set _reached to name       -- the first Apple Event: macOS decides here
        log "hearth:reached"      -- from here on, something may have happened
        set theCalendar to missing value
        repeat with c in calendars
            try
                if writable of c then
                    set theCalendar to c
                    exit repeat
                end if
            end try
        end repeat
        if theCalendar is missing value then set theCalendar to calendar 1
        tell theCalendar
            set newEvent to make new event with properties {summary:theTitle, start date:startDate, end date:endDate}
            if theNotes is not "" then set description of newEvent to theNotes
        end tell
    end tell
    return "created"
end run
"""

MAIL_DRAFT_SCRIPT = """
on run argv
    set theSubject to item 1 of argv
    set theBody to item 2 of argv
    tell application "Mail"
        set _reached to name       -- the first Apple Event: macOS decides here
        log "hearth:reached"      -- from here on, something may have happened
        set draft to make new outgoing message with properties {subject:theSubject, content:theBody, visible:true}
        repeat with i from 3 to (count of argv)
            tell draft to make new to recipient at end of to recipients with properties {address:(item i of argv)}
        end repeat
        activate
    end tell
    return "draft opened"
end run
"""


def _run_reminder(runner: Runner, p: dict) -> str:
    due = p.get("due")
    parts = [str(x) for x in parse_datetime(due)] if due else ["0", "0", "0", "0", "0"]
    runner.osascript(REMINDER_SCRIPT,
                     [p["title"], p.get("notes", ""), "1" if due else "0", *parts],
                     app="Reminders")
    return "reminder created in Reminders"


def _run_event(runner: Runner, p: dict) -> str:
    y, mo, d, hh, mm = parse_datetime(p["start"])
    runner.osascript(EVENT_SCRIPT, [p["title"], p.get("notes", ""), str(y), str(mo), str(d),
                                    str(hh), str(mm), str(p.get("minutes", "60"))],
                     app="Calendar")
    return "event created in Calendar (check it before it matters)"


GMAIL_COMPOSE = "https://mail.google.com/mail/"
# Google rejects request lines longer than ~8,200 characters with a bare "400 Bad Request"
# (measured), and a signed-out redirect re-encodes the whole link again. Percent-encoding turns
# one character into 3 (space) to 12 (emoji), so a 4,000-character Hindi or Chinese body can
# reach 36,000+. Stay well under the limit and fall back to the clipboard for the body.
GMAIL_MAX_URL = 7000


def gmail_compose_url(to: list[str], subject: str, body: str, account: str = "") -> str:
    """A Gmail compose link with the fields filled in. Every value is percent-encoded, so text
    in the subject or body can never add or change parameters (e.g. a second recipient)."""
    params = {"view": "cm", "fs": "1", "to": ",".join(to), "su": subject, "body": body}
    if account:
        params["authuser"] = account
    return GMAIL_COMPOSE + "?" + urlencode(params, quote_via=quote, safe="")


def _run_email_draft(runner: Runner, p: dict) -> str:
    if runner.email == "gmail":
        url = gmail_compose_url(p["to"], p["subject"], p["body"], runner.gmail_account)
        if len(url) <= GMAIL_MAX_URL:
            runner.open_url(url)
            return "Gmail draft opened in your browser — nothing was sent"
        # Too long for a link: open the draft without the body and hand the body over via the
        # clipboard, rather than opening a "Bad Request" page and reporting success.
        short = gmail_compose_url(p["to"], p["subject"], "", runner.gmail_account)
        if len(short) > GMAIL_MAX_URL:
            raise ActionError("this draft's recipients and subject are too long for a Gmail link; "
                              "shorten them or set [actions] email = \"mail\"")
        runner.clipboard(p["body"])
        runner.open_url(short)
        return ("Gmail draft opened in your browser without the body, which was too long for a "
                "link — it is on your clipboard, paste it in (⌘V). Nothing was sent")
    runner.osascript(MAIL_DRAFT_SCRIPT, [p["subject"], p["body"], *p["to"]], app="Mail")
    return "draft opened in Mail — nothing was sent"


def _run_note(runner: Runner, p: dict) -> str:
    from .kb import safe_filename

    body = f"# {p['title']}\n\n{p['body']}\n"
    return runner.write_note(f"{safe_filename(p['title'])}.md", body)


def _run_open_url(runner: Runner, p: dict) -> str:
    return runner.open_url(p["url"])


def _run_clipboard(runner: Runner, p: dict) -> str:
    return runner.clipboard(p["text"])


def _lines(*pairs) -> list[str]:
    return [f"{label}: {value}" for label, value in pairs if value]


ACTIONS: dict[str, Action] = {
    a.name: a for a in [
        Action(
            "create_reminder", "Add a reminder to Reminders",
            (Field("title", "text", True, 200), Field("notes", "lines", max_len=1000),
             Field("due", "datetime", help="2026-10-05 or 2026-10-05 19:30")),
            _run_reminder,
            lambda p: _lines(("Reminder", p.get("title")), ("Due", p.get("due")),
                             ("Notes", p.get("notes"))),
        ),
        Action(
            "create_calendar_event", "Add an event to Calendar",
            (Field("title", "text", True, 200), Field("start", "datetime", True),
             Field("minutes", "number", help="length in minutes, default 60"),
             Field("notes", "lines", max_len=1000)),
            _run_event,
            lambda p: _lines(("Event", p.get("title")), ("Starts", p.get("start")),
                             ("Minutes", p.get("minutes", "60")), ("Notes", p.get("notes"))),
        ),
        Action(
            "draft_email", "Open an email draft for the user to review (never sends it)",
            (Field("to", "email_list", True), Field("subject", "text", True, 200),
             Field("body", "lines", True, MAX_TEXT)),
            _run_email_draft,
            lambda p: _lines(("To", ", ".join(p.get("to", []))), ("Subject", p.get("subject")),
                             ("Body", p.get("body"))),
        ),
        Action(
            "create_note", "Save a note in your knowledge base (Drafts folder)",
            (Field("title", "text", True, 80), Field("body", "lines", True, MAX_TEXT)),
            _run_note,
            lambda p: _lines(("Note", p.get("title")), ("Body", p.get("body"))),
        ),
        Action(
            "open_url", "Open a link in your browser",
            (Field("url", "url", True),),
            _run_open_url,
            lambda p: _lines(("Open", p.get("url"))),
        ),
        Action(
            "copy_to_clipboard", "Copy text to the clipboard",
            (Field("text", "lines", True, MAX_TEXT),),
            _run_clipboard,
            lambda p: _lines(("Copy", p.get("text"))),
        ),
    ]
}

NAMES = tuple(ACTIONS)


def get(name: str) -> Action:
    try:
        return ACTIONS[name]
    except (KeyError, TypeError):
        raise ActionError(f"unknown action: {str(name)[:40]}") from None


def validate(name: str, params) -> dict:
    return get(name).validate(params)


def needs(name: str, field: str) -> bool:
    """Does this action require this parameter? (An unknown action requires nothing.)"""
    action = ACTIONS.get(name)
    return bool(action) and any(f.name == field and f.required for f in action.fields)


def shown(name: str, params: dict) -> dict:
    """The parameters as they will run (validated and cleaned), for display. A card that would
    be refused is still shown, with invisible characters removed."""
    try:
        return validate(name, params)
    except ActionError:
        return {k: [clean_text(x) for x in v if isinstance(x, str)] if isinstance(v, list)
                else clean_text(v) if isinstance(v, str) else v for k, v in params.items()}


def preview(name: str, params: dict) -> list[str]:
    """What the card will do, line by line, cleaned the same way firing would clean it."""
    return get(name).preview(shown(name, params))


VERBS = {"create_reminder": "Create reminder", "create_calendar_event": "Add to Calendar",
         "draft_email": "Open draft", "create_note": "Save note", "open_url": "Open link",
         "copy_to_clipboard": "Copy"}


def verb(name: str) -> str:
    """The button that runs it, e.g. "Create reminder"."""
    get(name)
    return VERBS[name]


def consequence(name: str, params: dict, runner: "Runner | None" = None) -> str:
    """What will happen, in one plain sentence, before anything happens."""
    action = get(name)
    try:
        p = action.validate(params)
    except ActionError as e:
        return f"Can't run as it is: {e}."
    if name == "create_reminder":
        due = f", due {p['due']}" if p.get("due") else ""
        return f"Adds a reminder to Reminders{due}. You can change or delete it there."
    if name == "create_calendar_event":
        return (f"Adds an event to your calendar on {p['start']} for {p.get('minutes', '60')} "
                "minutes. Nobody is invited.")
    if name == "draft_email":
        runner = runner or Runner.from_config(config.load())   # where drafts really go
        n = len(p["to"])
        who = f"{n} recipient{'s' if n != 1 else ''}"
        if runner.email == "gmail":
            url = gmail_compose_url(p["to"], p["subject"], p["body"], runner.gmail_account)
            extra = ("" if len(url) <= GMAIL_MAX_URL else
                     " The body is too long for a link, so it goes to your clipboard instead.")
            return (f"Opens a Gmail draft to {who} in your browser; the draft travels to Google "
                    f"inside the link.{extra} Nothing is sent.")
        return f"Opens a draft to {who} in Mail. Nothing is sent."
    if name == "create_note":
        return "Saves a note in the Drafts folder of your knowledge base."
    if name == "open_url":
        host = link_host(p["url"])
        return (f"Opens {host} in your browser." if host else
                "Can't run as it is: the link's host isn't valid.")
    return "Copies the text to your clipboard, replacing what's there."


def describe_all() -> str:
    """The action catalogue, as shown to a model."""
    out = []
    for a in ACTIONS.values():
        fields = ", ".join(
            f"{f.name}{'*' if f.required else ''}" + (f" ({f.help})" if f.help else "")
            for f in a.fields
        )
        out.append(f"- {a.name}: {a.summary}. Parameters: {fields}")
    return "\n".join(out)


def run(name: str, params: dict, runner: Runner | None = None) -> str:
    """Validate once more, then carry out the action. Called only after the user fires a card."""
    action = get(name)
    clean = action.validate(params)
    runner = runner or Runner()
    result = action.run(runner, clean)
    # A dry run must never claim something happened.
    return f"dry run — nothing was changed ({action.summary.lower()})" if runner.dry_run else result
