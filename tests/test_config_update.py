import stat
import tomllib

import pytest

from hearth import cli, config, doctor

OLD = """\
# my own comment at the top
[profile]
names = ["Ankush"]   # me

[llm.local]
provider = "ollama"
model = "llama3:8b"          # I changed this
url = "http://127.0.0.1:11434"

[kb]
path = "~/Notes/Hearth"

[sources.files]
enabled = true
paths = ["~/Documents"]

[schedule]
hour = 5

[mcp.clients.work]
allow = ["Topics/*"]
deny = []
"""


def upd(text):
    return config.update_text(text)


def behaviour(text):
    return config.parse(tomllib.loads(text))


def same(a, b):
    return config._same_behaviour(behaviour(a), behaviour(b))


def without(text, section):
    """The default config with one section's block removed."""
    lines, out, skipping = text.split("\n"), [], False
    for line in lines:
        if line.strip().startswith("["):
            skipping = line.strip() == f"[{section}]"
        if not skipping:
            out.append(line)
    return "\n".join(out)


# --- what is detected -----------------------------------------------------------------------

def test_missing_sections_are_listed_but_access_rules_never():
    names = [m.describe() for m in config.missing_settings(OLD)]
    assert "[actions]" in names and "[privacy]" in names and "[llm.cloud]" in names
    assert "[schedule] minute" in names and "[schedule] require_ac_power" in names
    assert "[sources.files] max_files_per_run" in names
    assert not any("mcp.clients" in n for n in names)
    assert "[profile]" not in names and "[llm.local]" not in names


def test_current_default_needs_nothing():
    assert config.missing_settings(config.DEFAULT_CONFIG) == []


# --- the core promise: user text kept, behaviour unchanged ---------------------------------

def test_update_keeps_everything_the_user_wrote_and_behaves_the_same():
    new, added, skipped = upd(OLD)
    for line in OLD.splitlines():
        assert line in new
    assert same(OLD, new)
    new_raw = tomllib.loads(new)
    assert new_raw["llm"]["local"]["model"] == "llama3:8b"
    assert new_raw["schedule"]["hour"] == 5
    assert "default" not in new_raw["mcp"]["clients"]
    assert config.missing_settings(new) == [] and skipped == []


def test_deleted_files_section_stays_off():
    """Review, high: deleting [sources.files] (to stop file scanning) must not turn it back on."""
    old = without(config.DEFAULT_CONFIG, "sources.files")
    assert behaviour(old).source("files").enabled is False
    new, added, _ = upd(old)
    assert "[sources.files]" in [a.describe() for a in added]
    files = tomllib.loads(new)["sources"]["files"]
    assert files["enabled"] is False and files["paths"] == []
    assert same(old, new)


def test_missing_enabled_key_gets_the_value_hearth_already_uses():
    old = OLD.replace("enabled = true\n", "")               # files: only paths set
    assert behaviour(old).source("files").enabled is False
    new, _, _ = upd(old)
    assert tomllib.loads(new)["sources"]["files"]["enabled"] is False
    assert same(old, new)


def test_added_values_match_absent_defaults_everywhere():
    """Every section and key added to a bare config keeps the behaviour of the bare config."""
    bare = "[profile]\nnames = []\n"
    new, added, _ = upd(bare)
    assert added and same(bare, new)


def test_missing_keys_go_into_their_own_section():
    new, _, _ = upd(OLD)
    lines = new.splitlines()
    sched = lines.index("[schedule]")
    nxt = next(i for i in range(sched + 1, len(lines)) if lines[i].startswith("["))
    block = lines[sched:nxt]
    assert "hour = 5" in block
    assert any(line.startswith("minute = ") for line in block)


def test_added_sections_bring_their_explanations():
    new, _, _ = upd(OLD)
    assert "# Where email-draft cards open." in new and 'email = "mail"' in new


def test_update_is_idempotent():
    once, _, _ = upd(OLD)
    twice, added, _ = upd(once)
    assert twice == once and added == []


# --- headers written unusually (review, high) -----------------------------------------------

def test_quoted_header_is_a_section_boundary():
    old = ('[profile]\nnames = ["A"]\n\n[schedule]\nhour = 5\n\n'
           '[mcp.clients."claude desktop"]\nallow = ["Topics/*"]\ndeny = []\n')
    new, added, _ = upd(old)
    raw = tomllib.loads(new)
    assert "minute" in raw["schedule"]
    assert set(raw["mcp"]["clients"]["claude desktop"]) == {"allow", "deny"}
    assert same(old, new)


def test_spaced_header_is_matched_and_bounded():
    old = ('[profile]\nnames = []\n\n[sources.files]\npaths = ["~/Work"]\n\n'
           '[ sources.notes ]\nenabled = false\n')
    new, _, _ = upd(old)
    raw = tomllib.loads(new)
    assert raw["sources"]["files"]["enabled"] is False            # files still off
    assert raw["sources"]["notes"] == {"enabled": False}           # notes untouched
    assert same(old, new)
    again, added, _ = upd(new)                                     # second run: no crash
    assert added == []


def test_header_text_inside_a_multiline_string_is_harmless():
    old = ('[privacy]\ndeny_terms = ["""x\n[schedule]\ny"""]\n\n[schedule]\nhour = 4\n')
    new, _, _ = upd(old)
    assert same(old, new)
    assert tomllib.loads(new)["privacy"]["deny_terms"] == ["x\n[schedule]\ny"]


def test_inline_table_parent_is_skipped_not_crashed():
    old = 'llm = { local = { model = "llama3:8b" } }\n\n[profile]\nnames = []\n'
    new, added, skipped = upd(old)
    assert "[llm.cloud]" in [s.describe() for s in skipped]
    assert tomllib.loads(new)["llm"]["local"]["model"] == "llama3:8b"
    assert same(old, new)


def test_dotted_key_sections_are_skipped():
    old = 'schedule.hour = 4\n[profile]\nnames = []\n'
    new, added, skipped = upd(old)
    assert "[schedule] minute" in [s.describe() for s in skipped]
    assert tomllib.loads(new)["schedule"]["hour"] == 4


# --- text details ---------------------------------------------------------------------------

def test_crlf_line_endings_are_preserved():
    old = OLD.replace("\n", "\r\n")
    new, added, _ = upd(old)
    assert added and "\r\n" in new and "\n" not in new.replace("\r\n", "")


def test_unicode_line_separator_inside_a_value_survives():
    old = OLD.replace('names = ["Ankush"]', 'names = ["Ann Lee"]')
    new, _, _ = upd(old)
    assert tomllib.loads(new)["profile"]["names"] == ["Ann Lee"]


# --- files ----------------------------------------------------------------------------------

@pytest.fixture
def old_file(hearth_home):
    config.ensure_private_dir(config.data_dir())
    path = config.config_path()
    path.write_text(OLD)
    path.chmod(0o600)
    return path


def test_update_file_writes_a_new_backup_each_time(old_file):
    (old_file.parent / "config.toml.bak").write_text("my own backup")
    added, _, backup = config.update_file(old_file)
    assert added and backup.read_text() == OLD and backup.name.startswith("config.toml.bak-")
    assert (old_file.parent / "config.toml.bak").read_text() == "my own backup"
    assert stat.S_IMODE(old_file.stat().st_mode) == 0o600


def test_dry_run_validates_but_changes_nothing(old_file):
    added, _, backup = config.update_file(old_file, dry_run=True)
    assert added and backup is None and old_file.read_text() == OLD
    old_file.write_text(OLD.replace("hour = 5", "hour = 99"))
    with pytest.raises(config.ConfigError):
        config.update_file(old_file, dry_run=True)


@pytest.mark.parametrize("broken", [
    OLD.replace("hour = 5", "hour = 99"),         # invalid value
    OLD.replace("hour = 5", "hour = "),           # TOML syntax error
])
def test_broken_existing_config_is_reported_not_touched(old_file, broken):
    old_file.write_text(broken)
    with pytest.raises(config.ConfigError):
        config.update_file(old_file)
    assert old_file.read_text() == broken


# --- doctor and CLI -------------------------------------------------------------------------

def test_doctor_mentions_only_what_update_can_add(old_file):
    check, cfg = doctor.check_config()
    _, addable, _ = config.update_text(OLD)
    assert check.status == doctor.WARN and f"{len(addable)} newer setting(s)" in check.detail
    assert "hearth config update" in check.fix


def test_doctor_does_not_nag_about_unfixable_settings(hearth_home):
    config.ensure_private_dir(config.data_dir())
    text = config.DEFAULT_CONFIG.replace("[schedule]\nhour = 3\nminute = 0\n"
                                         "require_ac_power = true\n", "")
    config.config_path().write_text("schedule = { hour = 4 }\n" + text)
    check, _ = doctor.check_config()
    assert check.status == doctor.OK


def test_doctor_is_quiet_when_up_to_date(hearth_home):
    config.write_default()
    assert doctor.check_config()[0].status == doctor.OK


def test_cli_config_update_flow(old_file, capsys):
    assert cli.main(["config", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Would add" in out and "+ [actions]" in out and "Nothing was changed" in out
    assert old_file.read_text() == OLD

    assert cli.main(["config", "update"]) == 0
    out = capsys.readouterr().out
    assert "Added" in out and "behaves exactly as before" in out and "Backup:" in out

    assert cli.main(["config"]) == 0
    assert "Nothing to add" in capsys.readouterr().out


def test_cli_lists_settings_to_add_by_hand(hearth_home, capsys):
    config.ensure_private_dir(config.data_dir())
    config.config_path().write_text('llm = { local = { model = "x" } }\n[profile]\nnames = []\n')
    assert cli.main(["config"]) == 0
    out = capsys.readouterr().out
    assert "could not be placed safely" in out and "[llm.cloud]" in out


def test_cli_config_path_and_missing_file(hearth_home, capsys):
    assert cli.main(["config", "path"]) == 0
    assert capsys.readouterr().out.strip().endswith(".hearth/config.toml")
    assert cli.main(["config"]) == 1
    assert "hearth init" in capsys.readouterr().err


@pytest.mark.parametrize("broken, message", [
    (OLD.replace("hour = 5", "hour = 99"), "hour must be"),
    (OLD.replace("hour = 5", "hour = "), "config.toml"),
])
def test_cli_reports_broken_config_cleanly(old_file, capsys, broken, message):
    old_file.write_text(broken)
    assert cli.main(["config"]) == 2
    assert message in capsys.readouterr().err


# --- review round 2 -------------------------------------------------------------------------

def test_comment_introducing_the_next_section_stays_with_it():
    old = ('[profile]\nnames = []\n\n[schedule]\nhour = 5\n\n'
           '# Claude Desktop may only read Topics\n[mcp.clients.claude]\n'
           'allow = ["Topics/*"]\ndeny = []\n')
    new, added, _ = upd(old)
    lines = new.split("\n")
    comment = lines.index("# Claude Desktop may only read Topics")
    assert lines[comment + 1] == "[mcp.clients.claude]"            # still attached
    assert lines[lines.index("hour = 5") + 1].startswith("minute = ")
    assert same(old, new)


def test_commented_out_block_is_not_extended():
    old = ('[profile]\nnames = []\n\n[schedule]\nhour = 5\n\n'
           '# Uncomment to let Claude Desktop see Work:\n# [mcp.clients.claude]\n'
           '# allow = ["Topics/Work/*"]\n\n[mcp.clients.default]\nallow = ["*"]\ndeny = []\n')
    new, _, _ = upd(old)
    lines = new.split("\n")
    block_end = lines.index('# allow = ["Topics/Work/*"]')
    assert not lines[block_end + 1].startswith(("minute", "require_ac_power"))
    uncommented = new.replace("# [mcp.clients.claude]", "[mcp.clients.claude]").replace(
        '# allow = ["Topics/Work/*"]', 'allow = ["Topics/Work/*"]')
    behaviour(uncommented)                                          # still a valid config


def test_keys_can_be_added_to_an_empty_section():
    old = '[profile]\nnames = []\n\n[privacy]\n# deny_terms = ["acme"]\n\n[schedule]\nhour = 4\n'
    new, added, skipped = upd(old)
    assert "[privacy] deny_terms" in [a.describe() for a in added]
    assert not [s for s in skipped if s.section == "privacy"]
    assert tomllib.loads(new)["privacy"]["deny_terms"] == []
    assert same(old, new)


def test_lookalike_header_in_a_string_does_not_block_the_real_one():
    old = ('[privacy]\ndeny_terms = ["""x\n[schedule]\ny"""]\n\n[schedule]\nhour = 4\n')
    new, added, _ = upd(old)
    assert "[schedule] minute" in [a.describe() for a in added]
    assert tomllib.loads(new)["schedule"]["minute"] == 0
    assert tomllib.loads(new)["privacy"]["deny_terms"] == ["x\n[schedule]\ny"]


def test_classic_mac_line_endings_update_consistently(hearth_home):
    config.ensure_private_dir(config.data_dir())
    path = config.config_path()
    path.write_bytes(OLD.replace("\n", "\r").encode())
    check, _ = doctor.check_config()
    assert check.status == doctor.WARN
    added, _, _ = config.update_file(path)
    assert added and b"\n" not in path.read_bytes()
    assert doctor.check_config()[0].status == doctor.OK


def test_failed_write_leaves_the_original_untouched(old_file, monkeypatch):
    """Review round 2: an interrupted or failed write must never leave a cut-off config."""
    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(config.os, "replace", boom)
    with pytest.raises(config.ConfigError, match="your file is unchanged") as e:
        config.update_file(old_file)
    assert old_file.read_text() == OLD
    assert "backup:" in str(e.value)
    assert not list(old_file.parent.glob(".config-*.tmp"))


def test_read_only_folder_is_a_clean_error(old_file):
    old_file.parent.chmod(0o500)
    try:
        with pytest.raises(config.ConfigError, match="nothing was changed|unchanged"):
            config.update_file(old_file)
    finally:
        old_file.parent.chmod(0o700)
    assert old_file.read_text() == OLD


def test_backups_are_exclusive_within_the_same_second(old_file, monkeypatch):
    monkeypatch.setattr(config.time, "strftime", lambda fmt: "20260918-120000")
    first = config._exclusive_backup(old_file, b"one")
    second = config._exclusive_backup(old_file, b"two")
    assert first != second
    assert first.read_bytes() == b"one" and second.read_bytes() == b"two"


def test_non_utf8_file_is_a_clean_error(old_file, capsys):
    old_file.write_bytes(b"[profile]\nnames = [\"\xff\xfe\"]\n")
    assert cli.main(["config"]) == 2
    assert "not UTF-8" in capsys.readouterr().err
    check, _ = doctor.check_config()
    assert check.status == doctor.FAIL and "not UTF-8" in check.detail


@pytest.mark.parametrize("bad", ['[schedule]\nhour = "3"\n', "profile = []\n",
                                 "[schedule]\nminute = nan\n"])
def test_wrong_types_are_clean_errors(hearth_home, capsys, bad):
    config.ensure_private_dir(config.data_dir())
    config.config_path().write_text(bad)
    assert cli.main(["config"]) == 2
    assert "Config error" in capsys.readouterr().err


# --- review round 3 -------------------------------------------------------------------------

def test_failed_backup_leaves_nothing_behind(old_file, monkeypatch):
    real_fdopen = config.os.fdopen

    class Full:
        def __init__(self, f):
            self.f = f
        def __enter__(self):
            return self
        def __exit__(self, *a):
            self.f.close()
        def write(self, data):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(config.os, "fdopen",
                        lambda fd, mode, **kw: Full(real_fdopen(fd, mode, **kw)))
    with pytest.raises(config.ConfigError, match="nothing was changed"):
        config.update_file(old_file)
    assert old_file.read_text() == OLD
    assert not list(old_file.parent.glob("config.toml.bak-*"))


def test_backup_is_private_from_the_start(old_file):
    backup = config._exclusive_backup(old_file, b"x")
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600


def test_read_only_config_is_left_alone(old_file):
    old_file.chmod(0o400)
    try:
        with pytest.raises(config.ConfigError, match="read-only"):
            config.update_file(old_file)
        assert old_file.read_text() == OLD
        assert not list(old_file.parent.glob("config.toml.bak-*"))
    finally:
        old_file.chmod(0o600)


def test_file_permissions_are_kept(old_file):
    old_file.chmod(0o640)
    config.update_file(old_file)
    assert stat.S_IMODE(old_file.stat().st_mode) == 0o640


@pytest.mark.parametrize("raw", [
    b'[profile]\nnames = ["Ann"]\r# pasted note\n[schedule]\nhour = 3\n',
    b'[schedule]\rhour = 4\r[kb]\rpath = "~/K"\r[sources.notes]\nenabled = false\n',
    b'[schedule]\r\nhour = 4\r[kb]\r\npath = "~/K"\r\n',
])
def test_mixed_line_endings_update_like_load_reads_them(hearth_home, raw):
    config.ensure_private_dir(config.data_dir())
    path = config.config_path()
    path.write_bytes(raw)
    before = config.load(path)
    assert doctor.check_config()[0].status == doctor.WARN        # doctor and update agree
    added, _, _ = config.update_file(path)
    assert added
    after = config.load(path)
    assert config._same_behaviour(before, after)


def test_lookalike_header_inside_the_same_section_is_skipped_past():
    text = config.DEFAULT_CONFIG.replace(
        'deny_terms = []                 # items mentioning any of these are treated as sensitive\n'
        'redact_names = false',
        'deny_terms = ["""\n[internal]\n"""]')
    new, added, skipped = upd(text)
    assert "[privacy] redact_names" in [a.describe() for a in added]
    # TOML drops the newline right after an opening triple quote.
    assert tomllib.loads(new)["privacy"]["deny_terms"] == ["[internal]\n"]
