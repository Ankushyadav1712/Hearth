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
MAX_TEXT = 4000
MAX_LIST = 10


class ActionError(ValueError):
    """Invalid parameters, or an action that could not be carried out."""


# --- parameter schema -----------------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    name: str
    kind: str                    # text | lines | email_list | url | datetime | filename | number
    required: bool = False
    max_len: int = 200
    help: str = ""


# What a card may contain is what the user can see. Removed:
#   - every format character (category Cf): bidi overrides and isolates (which can reverse a
#     file name or a link), zero-width spaces, word joiners, BOM, soft hyphens, interlinear
#     annotations, and the invisible "tag" characters that can smuggle a whole hidden sentence
#     into a clipboard or a draft. Kept: the joiners U+200C/U+200D that emoji sequences and
#     scripts like Hindi need;
#   - controls (C0 and C1, newlines kept), line/paragraph separators, surrogates, private use;
#   - characters that look like nothing: Hangul fillers, the blank Braille pattern, the
#     combining grapheme joiner, Khmer inherent vowels;
#   - code points with no character assigned yet (they render as nothing), and the whole
#     U+E0000-E0FFF block (tags, the supplementary variation selectors and the unassigned
#     code points between them);
#   - a variation selector that doesn't directly follow a symbol, digit or ideograph (runs of
#     them can carry hidden data), and likewise Mongolian variant selectors;
#   - a joiner (U+200C, U+200D) that isn't between two visible characters: runs of them are
#     invisible bits.
_JOINERS = frozenset("\u200c\u200d")
_BLANK = frozenset("\u115f\u1160\u3164\uffa0\u2800\u034f\u17b4\u17b5")
_DROP_CATEGORIES = frozenset({"Cf", "Cc", "Cs", "Co", "Cn", "Zl", "Zp"})
_MONGOLIAN_FVS = frozenset("\u180b\u180c\u180d\u180f")


def _selector(c: str) -> bool:
    return "\ufe00" <= c <= "\ufe0f"


def clean_text(value: str) -> str:
    """Text as it will be shown and used, with nothing in it the user can't see. Never raises."""
    out: list[str] = []
    for c in value:
        if c == "\n":
            out.append(c)
            continue
        if c in _BLANK or "\U000e0000" <= c <= "\U000e0fff":
            continue
        if unicodedata.category(c) in _DROP_CATEGORIES and c not in _JOINERS:
            continue
        if _selector(c) and not (out and _takes_selector(out[-1])):
            continue
        if c in _MONGOLIAN_FVS and not (out and "\u1820" <= out[-1] <= "\u18aa"):
            continue
        out.append(c)
    # A joiner stays only between two visible characters, one at a time.
    return "".join(c for i, c in enumerate(out)
                   if c not in _JOINERS or (0 < i < len(out) - 1 and _visible(out[i - 1])
                                            and _visible(out[i + 1])))


def _visible(c: str) -> bool:
    return not c.isspace() and c not in _JOINERS


def _takes_selector(c: str) -> bool:
    """Can a variation selector follow this character and mean something? Symbols and emoji
    (❤️), digits and # * (keycaps like 1️⃣), CJK ideographs. Not letters, spaces or another
    selector, where it would only be hidden data."""
    if c.isspace():
        return False
    return (unicodedata.category(c)[0] == "S" or c.isdigit() or c in "#*"
            or "\u2e80" <= c <= "\u9fff" or "\U00020000" <= c <= "\U0003134f")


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
        host = parts.hostname
        port = parts.port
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
        mapped = idna.encode(host.rstrip("."), uts46=True, std3_rules=True,
                             transitional=False).decode("ascii").lower()
    except (idna.IDNAError, UnicodeError, ValueError):
        raise ActionError("the link's host isn't a valid name") from None
    if not mapped or "%" in mapped:
        raise ActionError("the link's host isn't a valid name")
    last = mapped.rsplit(".", 1)[-1]
    if last.isdigit() or last.startswith("0x"):
        try:
            return str(ipaddress.IPv4Address(mapped))
        except ValueError:
            raise ActionError("the link's host isn't a plain IP address or name") from None
    return mapped + ("." if host.endswith(".") else "")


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
                 email: str = "mail", gmail_account: str = ""):
        self.kb_dir = kb_dir
        self.dry_run = dry_run
        self.email = email
        self.gmail_account = gmail_account

    @classmethod
    def from_config(cls, cfg: config.Config, dry_run: bool = False) -> "Runner":
        return cls(kb_dir=cfg.kb_dir, dry_run=dry_run, email=cfg.actions.email,
                   gmail_account=cfg.actions.gmail_account)

    def osascript(self, script: str, args: list[str], app: str = "the app") -> str:
        if self.dry_run:
            return "dry run: not executed"
        try:
            proc = subprocess.run(["/usr/bin/osascript", "-", *args], input=script,
                                  capture_output=True, text=True, timeout=TIMEOUT)
        except FileNotFoundError as e:  # pragma: no cover - macOS only
            raise ActionError("osascript not available (macOS only)") from e
        except subprocess.TimeoutExpired as e:
            raise ActionError("the app did not respond") from e
        if proc.returncode != 0:
            raise ActionError(_apple_error(proc.stderr, app))
        return proc.stdout.strip()

    def open_url(self, url: str) -> str:
        if self.dry_run:
            return "dry run: not opened"
        subprocess.run(["/usr/bin/open", url], check=False, timeout=TIMEOUT)
        return "opened in your browser"

    def clipboard(self, text: str) -> str:
        if self.dry_run:
            return "dry run: not copied"
        subprocess.run(["/usr/bin/pbcopy"], input=text, text=True, check=False, timeout=TIMEOUT)
        return "copied to the clipboard"

    def write_note(self, name: str, body: str) -> str:
        root = (self.kb_dir or config.load().kb_dir) / "Drafts"
        path = root / name
        if path.resolve().parent != root.resolve():
            raise ActionError("note path escapes the Drafts folder")
        if self.dry_run:
            return f"dry run: would write {path}"
        root.mkdir(parents=True, exist_ok=True)
        if path.exists():  # never overwrite
            path = root / f"{path.stem} ({int(time.time())}).md"
        path.write_text(body)
        path.chmod(config.FILE_MODE)
        return f"saved {path}"


def _apple_error(stderr: str, app: str = "the app") -> str:
    text = " ".join(stderr.split())
    if "-1743" in text or "not allowed" in text.lower():
        from .sources.base import fda_app

        # Permission belongs to whatever started Hearth: a terminal, or under launchd (the
        # nightly job, the menu bar's helper) the Python app itself.
        return (f"macOS blocked this. Allow {fda_app()} to control {app} in System Settings "
                "→ Privacy & Security → Automation, then try again.")
    return text[:200] or "the app reported an error"


REMINDER_SCRIPT = """
on run argv
    set theTitle to item 1 of argv
    set theNotes to item 2 of argv
    set hasDue to item 3 of argv
    tell application "Reminders"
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
