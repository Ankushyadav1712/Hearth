import stat
import tomllib

import pytest

from hearth import config


def test_default_config_parses_with_safe_defaults():
    cfg = config.parse(tomllib.loads(config.DEFAULT_CONFIG))
    assert cfg.actions.email == "mail" and cfg.actions.gmail_account == ""
    assert cfg.cloud.enabled is False
    assert cfg.local.model == "qwen3:4b"
    assert cfg.source("files").enabled
    for chat in ("notes", "imessage", "whatsapp"):
        assert not cfg.source(chat).enabled
    assert cfg.source("imessage").include_chats == []


def test_load_without_file_returns_defaults():
    assert config.load().local.provider == "ollama"


def test_write_default_is_private_and_idempotent(hearth_home):
    path, created = config.write_default()
    assert created and path == hearth_home / ".hearth" / "config.toml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    path.write_text(path.read_text() + "\n# edited\n")
    _, created = config.write_default()
    assert not created
    assert "# edited" in path.read_text()


def test_kb_path_expands_against_hearth_home(hearth_home):
    assert config.load().kb_dir == hearth_home / "Hearth Knowledge"


@pytest.mark.parametrize(
    "toml, message",
    [
        ('[llm.local]\nprovider = "openai"', "must be 'ollama'"),
        ('[llm.cloud]\nprovider = "mystery"', "provider must be one of"),
        ('[llm.cloud]\ntasks = ["triage"]', "tasks may only include"),
        ('[llm.cloud]\nenabled = true\nprovider = "openai_compatible"', "requires url"),
        ('[sources.email]\nenabled = true', "unknown source"),
        ('[sources.files]\nenabeld = true', "unknown keys: enabeld"),
        ('[schedule]\nhour = 24', "hour must be"),
        ('[actions]\nemail = "outlook"', "email must be one of"),
        ('[actions]\ngmail_account = "me"', "gmail_account must be an email"),
        ('[actions]\ngmail_account = 1', "gmail_account must be text in quotes"),
        ('[actions]\ngmail_account = true', "gmail_account must be text in quotes"),
        ('[actions]\nemail = ["gmail"]', "email must be text in quotes"),
        ('[schedule]\nhour = "3"', "hour must be a whole number"),
        ('profile = []', "must be a section"),
        ('kb = "x"', "must be a section"),
        ('[kb]\npath = 5', "path must be text"),
        ('llm = 5', "must be a section"),
        ('sources = 5', "must be a section"),
        ('[llm.cloud]\ntasks = 5', "tasks must be a list"),
        ('[sources.files]\npaths = "~/Docs"', "paths must be a list"),
        ('[sources.files]\nenabled = "yes"', "enabled must be true or false"),
        ('[sources.whatsapp]\nchats = "some"', "chats must be one of"),
        ('[sources.whatsapp]\nchats = true', "chats must be text in quotes"),
        ('[sources.whatsapp]\nexclude_chats = "Sam"', "exclude_chats must be a list"),
    ],
)
def test_invalid_configs_are_rejected(toml, message):
    with pytest.raises(config.ConfigError, match=message):
        config.parse(tomllib.loads(toml))


def test_malformed_toml_raises_config_error(hearth_home):
    path, _ = config.write_default()
    path.write_text("[llm\n")
    with pytest.raises(config.ConfigError):
        config.load()
