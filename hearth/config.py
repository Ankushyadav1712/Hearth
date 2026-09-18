"""Configuration: paths, defaults, and the TOML config file at ~/.hearth/config.toml.

Every path can be relocated with the HEARTH_HOME environment variable (used by tests), so
nothing here ever needs to touch the real home directory during development.
"""

from __future__ import annotations

import os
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
include_chats = []              # explicit opt-in, e.g. ["+15551234567", "Family"]
days = 90

[sources.whatsapp]
enabled = false
include_chats = []
days = 90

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

[mcp.clients.default]
allow = ["*"]
deny = []
"""


@dataclass
class LocalLLM:
    provider: str = "ollama"
    model: str = "qwen3:4b"
    url: str = "http://127.0.0.1:11434"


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
    include_chats: list[str] = field(default_factory=list)
    days: int = 90
    max_files_per_run: int = 500


@dataclass
class Privacy:
    deny_terms: list[str] = field(default_factory=list)
    redact_names: bool = False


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
    mcp_clients: dict[str, McpClient] = field(default_factory=dict)

    @property
    def kb_dir(self) -> Path:
        return expand(self.kb_path)

    def source(self, name: str) -> SourceConfig:
        return self.sources.get(name, SourceConfig())


class ConfigError(ValueError):
    pass


SOURCE_NAMES = ("files", "notes", "imessage", "whatsapp")
CLOUD_PROVIDERS = ("anthropic", "openai", "openai_compatible")
CLOUD_TASKS = ("kb", "cards")
EMAIL_TARGETS = ("mail", "gmail")


def expand(path: str) -> Path:
    """Expand ~ against home_dir() so HEARTH_HOME relocates user paths too."""
    if path == "~" or path.startswith("~/"):
        return home_dir() / path[2:]
    return Path(path).expanduser()


def _pick(cls, raw: dict, section: str):
    known = set(cls.__dataclass_fields__)
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"[{section}] unknown keys: {', '.join(sorted(unknown))}")
    return cls(**raw)


def parse(raw: dict) -> Config:
    """Build a validated Config from parsed TOML."""
    llm = raw.get("llm", {})
    cfg = Config(
        profile=_pick(Profile, raw.get("profile", {}), "profile"),
        actions=_pick(Actions, raw.get("actions", {}), "actions"),
        local=_pick(LocalLLM, llm.get("local", {}), "llm.local"),
        cloud=_pick(CloudLLM, llm.get("cloud", {}), "llm.cloud"),
        kb_path=raw.get("kb", {}).get("path", "~/Hearth Knowledge"),
        privacy=_pick(Privacy, raw.get("privacy", {}), "privacy"),
        schedule=_pick(Schedule, raw.get("schedule", {}), "schedule"),
    )
    for name, section in raw.get("sources", {}).items():
        if name not in SOURCE_NAMES:
            raise ConfigError(f"unknown source [sources.{name}]")
        cfg.sources[name] = _pick(SourceConfig, section, f"sources.{name}")
    for name, section in raw.get("mcp", {}).get("clients", {}).items():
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
    return cfg


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        return parse(tomllib.loads(DEFAULT_CONFIG))
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    return parse(raw)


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
