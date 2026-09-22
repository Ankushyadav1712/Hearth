"""Configuration: paths, defaults, and the TOML config file at ~/.hearth/config.toml.

Every path can be relocated with the HEARTH_HOME environment variable (used by tests), so
nothing here ever needs to touch the real home directory during development.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DIR_MODE = 0o700
FILE_MODE = 0o600


def home_dir() -> Path:
    """The user's home, or HEARTH_HOME when set (tests, sandboxed runs)."""
    override = os.environ.get("HEARTH_HOME")
    return Path(override).expanduser() if override else Path.home()


def data_dir() -> Path:
    return home_dir() / ".hearth"


def config_path() -> Path:
    return data_dir() / "config.toml"


def db_path() -> Path:
    return data_dir() / "state.db"


DEFAULT_CONFIG = """\
# Hearth configuration. Everything runs locally unless [llm.cloud] is enabled.

[profile]
names = []                      # your own name(s), so Hearth never lists you as a contact

[llm.local]
provider = "ollama"
model = "qwen3:4b"
url = "http://127.0.0.1:11434"
vision_model = "gemma3:4b"      # describes images with little text; "" turns that off

[llm.cloud]
# Off by default. When enabled, only redacted text (never raw data) is sent,
# only for the tasks listed, and every request is logged (see `hearth egress`).
enabled = false
provider = "anthropic"          # anthropic | openai | openai_compatible
model = "claude-sonnet-5"
url = ""                        # only for openai_compatible
tasks = ["kb", "cards"]         # triage is always local

[kb]
path = "~/Hearth Knowledge"

[sources.files]
enabled = true
paths = ["~/Documents", "~/Desktop", "~/Downloads"]
max_files_per_run = 500

[sources.notes]
enabled = false

[sources.imessage]
enabled = false
chats = "listed"                # "listed": only the ones below. "all": every conversation except
                                # exclude_chats and numbers you never replied to and don't have in
                                # Contacts (where passcodes and delivery notices arrive).
                                # "everything": those one-way ones as well.
include_chats = []              # explicit opt-in, e.g. ["+15551234567", "Family"]
exclude_chats = []              # never read these, whatever the mode above says
days = 90

[sources.whatsapp]
enabled = false
chats = "listed"
include_chats = []
exclude_chats = []
days = 90

[sources.calendar]
enabled = false
days = 30                       # past days to read
days_ahead = 60                 # upcoming days to read
include_subscribed = false      # calendars subscribed to in Calendar (e.g. holidays): true reads them

[sources.reminders]
enabled = false
days = 30                       # how far back completed reminders are read

[sources.mail]
enabled = false                 # the Mail app needs an account for this to find anything
days = 30
max_items = 300                 # newest messages per run

[sources.images]
enabled = false                 # screenshots and photos of documents in these folders
paths = ["~/Documents", "~/Desktop", "~/Downloads"]
max_items = 100                 # images per run (the newest ones on the first run)

[privacy]
deny_terms = []                 # items mentioning any of these are treated as sensitive
redact_names = false

[actions]
# Where email-draft cards open. "mail": a draft in the Mail app. "gmail": a Gmail compose window
# in your browser, using the Gmail session you're already signed into. Either way nothing is
# sent until you press Send. With "gmail", the draft (recipients, subject, body) reaches Google
# when the window opens, and the link stays in your browser history like any page you visit.
email = "mail"
gmail_account = ""              # optional: which signed-in Google account, e.g. "you@gmail.com"

[schedule]
hour = 3
minute = 0
require_ac_power = true

[sidekick]
key = ""                        # e.g. "cmd-shift-space": one key opens Hearth's panel from any
                                # app. Empty means no key is registered at all.
                                # Set it with `hearth sidekick key cmd-shift-space`.

[mcp.clients.default]
allow = ["*"]
deny = []
"""


@dataclass
class LocalLLM:
    provider: str = "ollama"
    model: str = "qwen3:4b"
    url: str = "http://127.0.0.1:11434"
    vision_model: str = "gemma3:4b"


@dataclass
class CloudLLM:
    enabled: bool = False
    provider: str = "anthropic"
    model: str = "claude-sonnet-5"
    url: str = ""
    tasks: list[str] = field(default_factory=lambda: ["kb", "cards"])


@dataclass
class SourceConfig:
    enabled: bool = False
    paths: list[str] = field(default_factory=list)
    chats: str = "listed"               # which conversations a chat source reads: see CHAT_MODES
    include_chats: list[str] = field(default_factory=list)
    exclude_chats: list[str] = field(default_factory=list)
    days: int = 90
    max_files_per_run: int = 500
    days_ahead: int = 60
    max_items: int = 300
    include_subscribed: bool = False    # calendar: also read subscribed calendars


@dataclass
class Privacy:
    deny_terms: list[str] = field(default_factory=list)
    redact_names: bool = False


@dataclass
class Sidekick:
    key: str = ""          # empty: no key is registered and no panel opens


@dataclass
class Schedule:
    hour: int = 3
    minute: int = 0
    require_ac_power: bool = True


@dataclass
class McpClient:
    allow: list[str] = field(default_factory=lambda: ["*"])
    deny: list[str] = field(default_factory=list)


@dataclass
class Actions:
    email: str = "mail"
    gmail_account: str = ""


@dataclass
class Profile:
    names: list[str] = field(default_factory=list)


@dataclass
class Config:
    profile: Profile = field(default_factory=Profile)
    actions: Actions = field(default_factory=Actions)
    local: LocalLLM = field(default_factory=LocalLLM)
    cloud: CloudLLM = field(default_factory=CloudLLM)
    kb_path: str = "~/Hearth Knowledge"
    sources: dict[str, SourceConfig] = field(default_factory=dict)
    privacy: Privacy = field(default_factory=Privacy)
    schedule: Schedule = field(default_factory=Schedule)
    sidekick: Sidekick = field(default_factory=Sidekick)
    mcp_clients: dict[str, McpClient] = field(default_factory=dict)

    @property
    def kb_dir(self) -> Path:
        return expand(self.kb_path)

    def source(self, name: str) -> SourceConfig:
        return self.sources.get(name) or SourceConfig(**SOURCE_DEFAULTS.get(name, {}))


class ConfigError(ValueError):
    pass


SOURCE_NAMES = ("files", "notes", "imessage", "whatsapp", "calendar", "reminders", "mail",
                "images")
# Sources whose data sits in app databases that macOS protects with Full Disk Access.
PROTECTED_SOURCES = ("notes", "imessage", "whatsapp", "calendar", "reminders", "mail")
# Per-source values used when a setting is absent (on top of SourceConfig's own defaults).
SOURCE_DEFAULTS: dict[str, dict] = {
    "calendar": {"days": 30},
    "reminders": {"days": 30},
    "mail": {"days": 30},
    "images": {"paths": ["~/Documents", "~/Desktop", "~/Downloads"], "max_items": 100},
}
CLOUD_PROVIDERS = ("anthropic", "openai", "openai_compatible")
# Which conversations a chat source reads. "all" leaves out the one-way ones — a number you have
# never replied to and don't have in Contacts, which is what a passcode or a delivery notice
# arrives as — because reading those means keeping them. "everything" reads those too.
CHAT_MODES = ("listed", "all", "everything")
CLOUD_TASKS = ("kb", "cards")
EMAIL_TARGETS = ("mail", "gmail")


def expand(path: str) -> Path:
    """Expand ~ against home_dir() so HEARTH_HOME relocates user paths too."""
    if path == "~" or path.startswith("~/"):
        return home_dir() / path[2:]
    return Path(path).expanduser()


_TYPE_CHECKS = {
    "str": lambda v: isinstance(v, str),
    "bool": lambda v: isinstance(v, bool),
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "list[str]": lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
}
_TYPE_WORDS = {"str": "text in quotes", "bool": "true or false", "int": "a whole number",
               "list[str]": 'a list of text, e.g. ["a", "b"]'}


def _table(value, section: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"[{section}] must be a section (a table), not a single value")
    return value


def _pick(cls, raw, section: str):
    raw = _table(raw, section)
    known = set(cls.__dataclass_fields__)
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"[{section}] unknown keys: {', '.join(sorted(unknown))}")
    for name, value in raw.items():
        kind = str(cls.__dataclass_fields__[name].type)
        check = _TYPE_CHECKS.get(kind)
        if check and not check(value):
            raise ConfigError(f"[{section}] {name} must be {_TYPE_WORDS[kind]}")
    return cls(**raw)


def parse(raw: dict) -> Config:
    """Build a validated Config from parsed TOML."""
    llm = _table(raw.get("llm", {}), "llm")
    kb = _table(raw.get("kb", {}), "kb")
    if not isinstance(kb.get("path", ""), str):
        raise ConfigError("[kb] path must be text in quotes")
    cfg = Config(
        profile=_pick(Profile, raw.get("profile", {}), "profile"),
        actions=_pick(Actions, raw.get("actions", {}), "actions"),
        local=_pick(LocalLLM, llm.get("local", {}), "llm.local"),
        cloud=_pick(CloudLLM, llm.get("cloud", {}), "llm.cloud"),
        kb_path=kb.get("path", "~/Hearth Knowledge"),
        privacy=_pick(Privacy, raw.get("privacy", {}), "privacy"),
        schedule=_pick(Schedule, raw.get("schedule", {}), "schedule"),
        sidekick=_pick(Sidekick, raw.get("sidekick", {}), "sidekick"),
    )
    for name, section in _table(raw.get("sources", {}), "sources").items():
        if name not in SOURCE_NAMES:
            raise ConfigError(f"unknown source [sources.{name}]")
        section = _table(section, f"sources.{name}")
        cfg.sources[name] = _pick(SourceConfig, {**SOURCE_DEFAULTS.get(name, {}), **section},
                                  f"sources.{name}")
    clients = _table(_table(raw.get("mcp", {}), "mcp").get("clients", {}), "mcp.clients")
    for name, section in clients.items():
        cfg.mcp_clients[name] = _pick(McpClient, section, f"mcp.clients.{name}")

    if cfg.local.provider != "ollama":
        raise ConfigError("[llm.local] provider must be 'ollama'")
    if cfg.cloud.provider not in CLOUD_PROVIDERS:
        raise ConfigError(f"[llm.cloud] provider must be one of {', '.join(CLOUD_PROVIDERS)}")
    if cfg.cloud.provider == "openai_compatible" and cfg.cloud.enabled and not cfg.cloud.url:
        raise ConfigError("[llm.cloud] openai_compatible requires url")
    bad_tasks = set(cfg.cloud.tasks) - set(CLOUD_TASKS)
    if bad_tasks:
        raise ConfigError(f"[llm.cloud] tasks may only include {', '.join(CLOUD_TASKS)}")
    if not isinstance(cfg.actions.email, str) or cfg.actions.email not in EMAIL_TARGETS:
        raise ConfigError(f"[actions] email must be one of {', '.join(EMAIL_TARGETS)} (in quotes)")
    account = cfg.actions.gmail_account
    if not isinstance(account, str) or (account and "@" not in account):
        raise ConfigError('[actions] gmail_account must be an email address in quotes, '
                          'e.g. "you@gmail.com"')
    if not (0 <= cfg.schedule.hour <= 23 and 0 <= cfg.schedule.minute <= 59):
        raise ConfigError("[schedule] hour must be 0-23 and minute 0-59")
    if cfg.sidekick.key:
        from .hotkey import BadKey, parse
        try:
            parse(cfg.sidekick.key)
        except BadKey as e:
            raise ConfigError(f"[sidekick] key: {e}") from None
    for name, source in cfg.sources.items():
        if source.chats not in CHAT_MODES:
            raise ConfigError(f"[sources.{name}] chats must be one of "
                              f"{', '.join(CHAT_MODES)} (in quotes)")
    return cfg


def read_config_text(path: Path, newline: str | None = None) -> str:
    try:
        with open(path, encoding="utf-8", newline=newline) as f:
            return f.read()
    except UnicodeDecodeError as e:
        raise ConfigError(f"{path} is not UTF-8 text ({e.reason})") from e
    except OSError as e:
        raise ConfigError(f"can't read {path}: {e.strerror}") from e


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        return parse(tomllib.loads(DEFAULT_CONFIG))
    try:
        raw = tomllib.loads(read_config_text(path))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    return parse(raw)


# Folders macOS protects: an app needs a permission to read what's inside them.
PROTECTED_FOLDERS = ("Desktop", "Documents", "Downloads", "Library/Mobile Documents")


def protected_folder(path: Path, home: Path | None = None) -> Path | None:
    """The protected folder (Desktop, Documents, Downloads, iCloud Drive) `path` is in, if it
    is: by spelling, and by what the folders really are, so a link into one, a different
    letter case (~/desktop) or another route to the same folder (/System/Volumes/Data/...)
    counts too. Only the folders themselves and the path's own ancestors are looked at."""
    home = home or home_dir()
    folders = [home / name for name in PROTECTED_FOLDERS]
    ids = {}
    for folder in folders:
        try:
            st = os.stat(folder)
        except (OSError, ValueError):
            continue
        ids[(st.st_dev, st.st_ino)] = folder
    candidates = [Path(path)]
    try:
        candidates.append(Path(os.path.realpath(path)))
    except (OSError, ValueError):
        pass
    for candidate in candidates:
        for folder in folders:
            if candidate == folder or folder in candidate.parents:
                return folder
        for place in (candidate, *candidate.parents):
            try:
                st = os.stat(place)
            except (OSError, ValueError):
                continue
            if (st.st_dev, st.st_ino) in ids:
                return ids[(st.st_dev, st.st_ino)]
    return None


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, DIR_MODE)


def write_default(overwrite: bool = False) -> tuple[Path, bool]:
    """Create the data dir and default config. Returns (path, created)."""
    ensure_private_dir(data_dir())
    path = config_path()
    if path.exists() and not overwrite:
        return path, False
    path.write_text(DEFAULT_CONFIG)
    os.chmod(path, FILE_MODE)
    return path, True


# --- bringing an older config file up to date -----------------------------------------------
#
# `hearth init` never overwrites an existing config, so settings added in later versions never
# appear in it. `hearth config update` adds what is missing, as text, so the user's values,
# comments and layout are untouched.
#
# Invariant: an update never changes what Hearth does. Every added setting gets the value Hearth
# already uses when that setting is absent (which can differ from the template, e.g. a deleted
# [sources.files] means "files off", not the template's "on"), every insertion is verified by
# re-parsing, and the file is only written if the old and new configs behave identically.
# [mcp.clients.*] (AI-app access rules) are never added.

NEVER_ADD = ("mcp.clients",)
_KEY = re.compile(r"^(\s*[A-Za-z_][A-Za-z0-9_-]*\s*=\s*)(.*?)(\s+#.*)?$")


@dataclass
class Missing:
    section: str
    key: str | None          # None: the whole section is missing
    text: str                # the template lines that would be added

    def describe(self) -> str:
        return f"[{self.section}]" if self.key is None else f"[{self.section}] {self.key}"


def _loads(text: str, where: str = "config") -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{where}: {e}") from e


def _template_sections() -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    for line in DEFAULT_CONFIG.splitlines():
        path = _header_path(line)
        if path:
            sections.append((".".join(path), [line]))
        elif sections:
            sections[-1][1].append(line)
    for _, lines in sections:
        while lines and not lines[-1].strip():
            lines.pop()
    return sections


def _header_path(line: str) -> tuple[str, ...] | None:
    """The table path a `[table]` header line opens, or None if the line isn't one."""
    kind = _header_kind(line)
    return kind if isinstance(kind, tuple) else None


def _header_kind(line: str):
    """A tuple path for a [table] header, True for any other header ([[array]] etc.), else None.
    Parsed with tomllib itself, so spaces and quoted keys are handled exactly as TOML does."""
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    try:
        parsed = tomllib.loads(stripped)
    except tomllib.TOMLDecodeError:
        return None
    path, node = [], parsed
    while isinstance(node, dict) and len(node) == 1:
        key, node = next(iter(node.items()))
        path.append(key)
    if isinstance(node, dict) and not node and path:
        return tuple(path)
    return True


def _lookup(raw: dict, dotted: str):
    node = raw
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _flat(d: dict, prefix: tuple = ()) -> dict[tuple, object]:
    out: dict[tuple, object] = {}
    for k, v in d.items():
        if isinstance(v, dict) and v:
            out.update(_flat(v, prefix + (k,)))
        else:
            out[prefix + (k,)] = v
    return out


def missing_settings(text: str) -> list[Missing]:
    """Settings in the current default config that this config file doesn't mention."""
    raw = _loads(text)
    out: list[Missing] = []
    for section, lines in _template_sections():
        if section.startswith(NEVER_ADD):
            continue
        table = _lookup(raw, section)
        if table is None:
            out.append(Missing(section, None, "\n".join(lines)))
            continue
        if not isinstance(table, dict):
            continue
        for line in lines[1:]:
            m = _KEY.match(line)
            key = m.group(1).split("=")[0].strip() if m else None
            if key and key not in table:
                out.append(Missing(section, key, line))
    return out


# What Hearth uses for each setting when it is absent from the file.
def _effective(cfg: "Config", section: str, key: str):
    if section == "kb":
        return {"path": cfg.kb_path}.get(key, _NO_VALUE)
    if section.startswith("sources."):
        obj = cfg.source(section.split(".", 1)[1])
    else:
        obj = {"profile": cfg.profile, "llm.local": cfg.local, "llm.cloud": cfg.cloud,
               "privacy": cfg.privacy, "schedule": cfg.schedule,
               "actions": cfg.actions}.get(section)
    return getattr(obj, key, _NO_VALUE) if obj is not None else _NO_VALUE


_NO_VALUE = object()


def _toml_value(value) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list) and all(isinstance(v, (str, int, bool)) for v in value):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    return None


def _as_effective(line: str, section: str, cfg: "Config") -> str:
    """The template line with its value replaced by what Hearth uses when it's absent."""
    m = _KEY.match(line)
    if not m:
        return line
    key = m.group(1).split("=")[0].strip()
    value = _effective(cfg, section, key)
    rendered = _toml_value(value) if value is not _NO_VALUE else None
    if rendered is None:
        return line
    return m.group(1) + rendered + (m.group(3) or "")


def _same_behaviour(a: "Config", b: "Config") -> bool:
    return (
        (a.profile, a.local, a.cloud, a.kb_path, a.privacy, a.schedule, a.actions,
         a.mcp_clients)
        == (b.profile, b.local, b.cloud, b.kb_path, b.privacy, b.schedule, b.actions,
            b.mcp_clients)
        and all(a.source(n) == b.source(n) for n in SOURCE_NAMES)
    )


def _insert_candidates(text: str, section: str, new_line: str):
    """Texts with `new_line` added to `section`, best placement first. Every header line that
    opens the section is tried, and every later header-looking line as a possible end (a
    lookalike inside a multi-line string simply fails the later re-parse check). The line goes
    right after the section's last setting, so comments that introduce the next section, or
    commented-out blocks, stay where they are."""
    lines = text.split("\n")
    target = tuple(section.split("."))
    for start, line in enumerate(lines):
        if _header_path(line) != target:
            continue
        ends = [i for i in range(start + 1, len(lines)) if _header_kind(lines[i])] + [len(lines)]
        for end in ends:
            last = end
            while last > start + 1 and (not lines[last - 1].strip()
                                        or lines[last - 1].lstrip().startswith("#")):
                last -= 1
            for at in dict.fromkeys((last, end)):      # after the last setting, else at the end
                yield "\n".join(lines[:at] + [new_line] + lines[at:])


def _same_leaf(a, b) -> bool:
    """Equality that treats NaN as equal to NaN and never confuses true with 1."""
    return type(a) is type(b) and repr(a) == repr(b)


def _verified(text: str, candidate: str, item: Missing) -> bool:
    try:
        old_raw, new_raw = tomllib.loads(text), tomllib.loads(candidate)
    except tomllib.TOMLDecodeError:
        return False
    old_flat, new_flat = _flat(old_raw), _flat(new_raw)
    prefix = tuple(item.section.split("."))
    for k, v in old_flat.items():
        if k in new_flat and _same_leaf(new_flat[k], v):
            continue
        # An empty table ({}) may gain its first keys, as long as they belong to this item.
        if v == {} and k == prefix[:len(k)] and isinstance(_lookup(new_raw, ".".join(k)), dict):
            continue
        return False                         # something the user had would change
    added = set(new_flat) - set(old_flat)
    if not added or not all(k[:len(prefix)] == prefix for k in added):
        return False                         # it landed somewhere else
    return item.key is None or prefix + (item.key,) in added


def _apply(text: str, item: Missing, cfg: "Config") -> str | None:
    """`text` with `item` added, or None if it can't be added safely."""
    if item.key is None:
        block = "\n".join(_as_effective(line, item.section, cfg)
                          for line in item.text.split("\n"))
        candidates = [text.rstrip("\n") + "\n\n" + block + "\n"]
    else:
        candidates = _insert_candidates(text, item.section,
                                        _as_effective(item.text, item.section, cfg))
    for candidate in candidates:
        if _verified(text, candidate, item):
            return candidate
    return None


def _line_ending(text: str) -> str:
    """The file's main line-ending style."""
    crlf = text.count("\r\n")
    lone_cr = text.count("\r") - crlf
    lone_lf = text.count("\n") - crlf
    counts = {"\n": lone_lf, "\r\n": crlf, "\r": lone_cr}
    return max(counts, key=lambda k: (counts[k], k == "\n"))


def update_text(text: str) -> tuple[str, list[Missing], list[Missing]]:
    """(new text, settings added, settings that must be added by hand)."""
    eol = _line_ending(text)
    # Read the way load() does (every CR, CRLF or LF is a line break), write back in the
    # file's main style.
    work = text.replace("\r\n", "\n").replace("\r", "\n")
    cfg = parse(_loads(work))
    added: list[Missing] = []
    skipped: list[Missing] = []
    for item in missing_settings(work):
        candidate = _apply(work, item, cfg)
        if candidate is None:
            skipped.append(item)
        else:
            work = candidate
            added.append(item)
    if added and not _same_behaviour(cfg, parse(_loads(work))):
        raise ConfigError("an update would change how Hearth behaves; nothing was written")
    return (work.replace("\n", eol) if eol != "\n" else work), added, skipped


def _exclusive_backup(path: Path, data: bytes) -> Path:
    """A new backup file (never an existing one), private from the moment it exists, and
    removed again if it can't be written completely."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    n = 0
    while True:
        backup = path.with_name(f"{path.name}.bak-{stamp}" + (f"-{n}" if n else ""))
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        except FileExistsError:
            n += 1
            continue
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
        return backup


def set_value(text: str, section: str, key: str, value: str) -> str:
    """The config text with one setting changed, and nothing else touched: comments, spacing
    and every other line stay exactly as they were. The result is parsed again and the setting
    read back before it is returned, so a wrong edit is never written."""
    line = f"{key} = {_toml_string(value)}"
    lines = text.split("\n")
    inside, done = False, False
    target = tuple(section.split("."))
    for i, raw in enumerate(lines):
        if _header_kind(raw):
            inside = _header_path(raw) == target
            continue
        if inside and "=" in raw and raw.split("=", 1)[0].strip() == key:
            _, _, after = raw.partition("=")
            before_hash, hash_, comment = after.partition("#")
            # Keep the note beside the setting exactly where its author put it.
            pad = before_hash[len(before_hash.rstrip()):]
            lines[i] = line + (pad + hash_ + comment if hash_ else "")
            done = True
            break
    if not done:
        for i, raw in enumerate(lines):
            if _header_kind(raw) and _header_path(raw) == target:
                lines.insert(i + 1, line)
                done = True
                break
    if not done:
        lines = text.split("\n") + ["", f"[{section}]", line]
    candidate = "\n".join(lines)

    parsed = _loads(candidate, "the changed config")
    got = parsed
    for part in section.split("."):
        got = got.get(part, {}) if isinstance(got, dict) else {}
    if not isinstance(got, dict) or got.get(key) != value:
        raise ConfigError(f"could not set [{section}] {key} without changing the rest of "
                          f"{config_path()}; edit it by hand")
    return candidate


def _toml_string(value: str) -> str:
    """A TOML basic string: the few characters that must be escaped, and nothing clever."""
    out = value.replace("\\", "\\\\").replace('"', '\\"')
    for bad, good in (("\n", "\\n"), ("\r", "\\r"), ("\t", "\\t")):
        out = out.replace(bad, good)
    return f'"{out}"'


def write_text_atomic(path: Path, text: str) -> None:
    """Write a config the caller has already built (see set_value)."""
    _write_atomic(path, text)


def _write_atomic(path: Path, text: str) -> None:
    """Write a complete new file next to the config, then swap it in, so an interrupted or
    failed write (full disk, crash) can never leave a cut-off config behind. The file keeps
    its own permissions."""
    target = Path(os.path.realpath(path))
    mode = stat.S_IMODE(os.stat(target).st_mode)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def update_file(path: Path | None = None, dry_run: bool = False
                ) -> tuple[list[Missing], list[Missing], Path | None]:
    """Add missing settings to the config file. Returns (added, skipped, backup path)."""
    path = path or config_path()
    text = read_config_text(path, newline="")
    load(path)                                # a broken file is reported, never rewritten
    new_text, added, skipped = update_text(text)
    if not added or dry_run:
        return added, skipped, None
    if not os.access(os.path.realpath(path), os.W_OK):
        raise ConfigError(f"{path} is read-only, so it was left as it is; make it writable "
                          "(chmod u+w) if you want to add the new settings")
    try:
        backup = _exclusive_backup(path, path.read_bytes())
    except OSError as e:
        raise ConfigError(f"can't write a backup next to {path}: {e.strerror}; "
                          "nothing was changed") from e
    try:
        _write_atomic(path, new_text)
    except OSError as e:
        raise ConfigError(f"can't update {path}: {e.strerror}; your file is unchanged "
                          f"(backup: {backup})") from e
    return added, skipped, backup
