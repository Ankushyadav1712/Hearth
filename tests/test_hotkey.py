"""G2: the one key that opens Hearth's panel (hearth/hotkey.py, `hearth sidekick`).

These rules are mirrored in the app (Core/HotKey.swift), which checks them again before
registering anything: a tampered status.json must not be able to make Hearth swallow ⌘C.
"""

import pytest

from hearth import cli, config, hotkey


@pytest.mark.parametrize("combo, keycode, modifiers, shown", [
    ("cmd-shift-space", 49, 256 + 512, "⇧⌘Space"),
    ("ctrl-space", 49, 4096, "⌃Space"),
    ("cmd-alt-h", 4, 256 + 2048, "⌥⌘H"),
    ("alt-shift-1", 18, 2048 + 512, "⌥⇧1"),
    ("cmd-f12", 111, 256, "⌘F12"),
    ("CMD-Shift-Space", 49, 256 + 512, "⇧⌘Space"),        # however it is typed
    ("cmd+shift+space", 49, 256 + 512, "⇧⌘Space"),
    ("command-option-period", 47, 256 + 2048, "⌥⌘Period"),
])
def test_a_key_the_app_can_register(combo, keycode, modifiers, shown):
    assert hotkey.parse(combo) == {"keycode": keycode, "modifiers": modifiers, "text": shown}


@pytest.mark.parametrize("combo, because", [
    ("space", "hold ⌘"),                         # no modifier at all
    ("shift-a", "capital letter"),               # shift alone is typing
    ("cmd", "only modifier keys"),
    ("", "say which key"),
    ("cmd-nope", "doesn't know the key"),
    ("cmd-sh1ft-a", "isn't ⌘"),
    ("cmd-space", "belongs to macOS"),           # Spotlight
    ("cmd-q", "belongs to macOS"),               # quit
    ("cmd-c", "belongs to macOS"),               # copy
    ("cmd-shift-4", "belongs to macOS"),         # a screenshot
    ("alt-c", "types a character"),              # ⌥C is ç
])
def test_a_key_hearth_refuses_and_says_why(combo, because):
    with pytest.raises(hotkey.BadKey, match=because):
        hotkey.parse(combo)


def test_every_key_in_the_table_can_be_used_with_command():
    """A table entry nobody can reach is a mistake in the table."""
    for name in hotkey.KEYS:
        combo = f"cmd-{name}"
        try:
            hotkey.parse(combo)
        except hotkey.BadKey as e:
            assert "belongs to macOS" in str(e), f"{combo}: {e}"


def test_the_table_has_no_two_keys_with_one_code():
    assert len(set(hotkey.KEYS.values())) == len(hotkey.KEYS)


# --- the command ------------------------------------------------------------------------------

def test_setting_the_key_writes_it_and_says_so(hearth_home, capsys):
    cli.main(["init"])
    capsys.readouterr()
    assert cli.main(["sidekick", "key", "cmd-shift-space"]) == 0
    assert "⇧⌘Space" in capsys.readouterr().out
    assert config.load().sidekick.key == "cmd-shift-space"

    assert cli.main(["sidekick"]) == 0                      # and shows it afterwards
    assert "⇧⌘Space" in capsys.readouterr().out


def test_nothing_is_registered_until_a_key_is_asked_for(hearth_home, capsys):
    cli.main(["init"])
    capsys.readouterr()
    assert config.load().sidekick.key == ""
    assert cli.main(["sidekick"]) == 0
    assert "No key is set" in capsys.readouterr().out


def test_a_refused_key_changes_nothing(hearth_home, capsys):
    cli.main(["init"])
    cli.main(["sidekick", "key", "cmd-shift-space"])
    capsys.readouterr()
    assert cli.main(["sidekick", "key", "cmd-c"]) == 1
    assert "belongs to macOS" in capsys.readouterr().err
    assert config.load().sidekick.key == "cmd-shift-space"   # the one that worked still stands


def test_turning_it_off_leaves_no_key(hearth_home, capsys):
    cli.main(["init"])
    cli.main(["sidekick", "key", "cmd-shift-space"])
    capsys.readouterr()
    assert cli.main(["sidekick", "key", "--off"]) == 0
    assert "no key is registered" in capsys.readouterr().out
    assert config.load().sidekick.key == ""


def test_changing_a_setting_keeps_the_note_written_beside_it(hearth_home):
    """People write themselves notes in config.toml. Changing a setting must not take them."""
    text = '[sidekick]\nkey = "ctrl-space"   # the one my hands know\n\n[schedule]\nhour = 3\n'
    out = config.set_value(text, "sidekick", "key", "cmd-shift-space")
    assert 'key = "cmd-shift-space"   # the one my hands know' in out
    assert out.endswith("[schedule]\nhour = 3\n")


def test_a_setting_the_file_does_not_have_yet_is_added_to_its_section(hearth_home):
    out = config.set_value('[sidekick]\n\n[schedule]\nhour = 3\n',
                           "sidekick", "key", "cmd-shift-space")
    assert '[sidekick]\nkey = "cmd-shift-space"' in out and "hour = 3" in out


def test_the_rest_of_the_config_is_left_exactly_as_it_was(hearth_home):
    path, _ = config.write_default()
    before = path.read_text()
    cli.main(["sidekick", "key", "cmd-shift-space"])
    after = path.read_text()
    changed = [(a, b) for a, b in zip(before.split("\n"), after.split("\n")) if a != b]
    assert len(changed) == 1 and "key" in changed[0][1]
    assert len(before.split("\n")) == len(after.split("\n"))   # nothing added or removed
