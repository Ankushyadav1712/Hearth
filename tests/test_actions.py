import subprocess

import pytest

from hearth import actions
from hearth.actions import ActionError, Field, Runner


class FakeRunner(Runner):
    def __init__(self, dry_run=False, **kw):
        super().__init__(dry_run=dry_run, **kw)
        self.scripts = []
        self.opened = []
        self.copied = []

    def osascript(self, script, args):
        self.scripts.append((script, args))
        return "ok"

    def open_url(self, url):
        self.opened.append(url)
        return "opened"

    def clipboard(self, text):
        self.copied.append(text)
        return "copied"


# --- field validation -----------------------------------------------------------------------

@pytest.mark.parametrize("value", ["2026-10-05", "2026-10-05 19:30", "2026-10-05T19:30"])
def test_datetime_accepted(value):
    assert actions.parse_datetime(value)[:3] == (2026, 10, 5)


@pytest.mark.parametrize("value", ["tomorrow", "05/10/2026", "2026-13-01", "2026-10-05 25:00",
                                   "", None, 20261005])
def test_datetime_rejected(value):
    with pytest.raises(ActionError):
        actions.parse_datetime(value)


def test_datetime_defaults_to_9am():
    assert actions.parse_datetime("2026-10-05")[3:] == (9, 0)


@pytest.mark.parametrize("url", [
    "http://example.com", "file:///etc/passwd", "javascript:alert(1)",
    "https://example.com/a b", 'https://x.com/"', "HTTPS://ok.com\nhttps://evil.com",
])
def test_only_clean_https_urls(url):
    with pytest.raises(ActionError):
        actions.validate("open_url", {"url": url})


def test_https_url_accepted():
    assert actions.validate("open_url", {"url": "https://example.com/x?y=1"})["url"]


@pytest.mark.parametrize("value", ["not-an-email", ["a@b.io", "oops"], [], ["a@b.io"] * 11])
def test_email_list_validation(value):
    with pytest.raises(ActionError):
        actions.validate("draft_email", {"to": value, "subject": "s", "body": "b"})


def test_email_list_accepts_single_string():
    clean = actions.validate("draft_email", {"to": "a@b.io", "subject": "s", "body": "b"})
    assert clean["to"] == ["a@b.io"]


def test_unknown_and_missing_parameters():
    with pytest.raises(ActionError, match="unknown parameter"):
        actions.validate("create_reminder", {"title": "t", "cc": "x"})
    with pytest.raises(ActionError, match="missing title"):
        actions.validate("create_reminder", {"notes": "n"})
    with pytest.raises(ActionError, match="parameters must be an object"):
        actions.validate("create_reminder", ["title"])


def test_unknown_action():
    with pytest.raises(ActionError, match="unknown action"):
        actions.validate("rm_rf", {})
    with pytest.raises(ActionError):
        actions.validate(None, {})


def test_text_limits_and_control_characters():
    with pytest.raises(ActionError, match="longer than"):
        actions.validate("create_reminder", {"title": "x" * 500})
    clean = actions.validate("create_reminder", {"title": "hi\x07 there\r\n"})
    assert clean["title"] == "hi there"
    with pytest.raises(ActionError, match="empty value"):
        actions.validate("create_reminder", {"title": "   "})


def test_minutes_bounds():
    assert actions.validate("create_calendar_event",
                            {"title": "t", "start": "2026-10-05", "minutes": 45})["minutes"] == "45"
    for bad in [0, 5000, "soon"]:
        with pytest.raises(ActionError):
            actions.validate("create_calendar_event",
                             {"title": "t", "start": "2026-10-05", "minutes": bad})


def test_filename_field_rejects_paths():
    f = Field("name", "filename")
    assert actions._validate_field(f, "notes") == "notes.md"
    for bad in ["../escape", "a/b.md", ".hidden", "x" * 100]:
        with pytest.raises(ActionError):
            actions._validate_field(f, bad)


# --- running --------------------------------------------------------------------------------

def test_reminder_passes_text_as_arguments_only():
    runner = FakeRunner()
    evil = 'Buy milk" & (do shell script "rm -rf ~") & "'
    actions.run("create_reminder", {"title": evil, "due": "2026-10-05 19:30"}, runner)
    [(script, args)] = runner.scripts
    assert evil not in script            # text never reaches the script body
    assert args[0] == evil               # only as an argument
    assert args[2] == "1" and args[3:] == ["2026", "10", "5", "19", "30"]


def test_reminder_without_due():
    runner = FakeRunner()
    actions.run("create_reminder", {"title": "Call Luis"}, runner)
    assert runner.scripts[0][1][2] == "0"


def test_event_arguments():
    runner = FakeRunner()
    actions.run("create_calendar_event",
                {"title": "Dentist", "start": "2026-10-05 09:30", "minutes": "45"}, runner)
    args = runner.scripts[0][1]
    assert args[0] == "Dentist" and args[2:] == ["2026", "10", "5", "9", "30", "45"]


def test_email_draft_never_sends():
    runner = FakeRunner()
    result = actions.run("draft_email",
                         {"to": ["a@b.io", "c@d.io"], "subject": "Hi", "body": "Text"}, runner)
    script, args = runner.scripts[0]
    assert "send" not in script.lower()
    assert args == ["Hi", "Text", "a@b.io", "c@d.io"]
    assert "nothing was sent" in result


def test_note_is_written_inside_drafts(tmp_path):
    runner = Runner(kb_dir=tmp_path)
    actions.run("create_note", {"title": "Trip/Ideas: 2026?", "body": "Book Sintra"}, runner)
    written = list((tmp_path / "Drafts").glob("*.md"))
    assert [p.name for p in written] == ["Trip Ideas 2026.md"]
    assert written[0].read_text() == "# Trip/Ideas: 2026?\n\nBook Sintra\n"
    assert oct(written[0].stat().st_mode & 0o777) == "0o600"


def test_note_never_overwrites(tmp_path):
    runner = Runner(kb_dir=tmp_path)
    for _ in range(2):
        actions.run("create_note", {"title": "Same", "body": "x"}, runner)
    assert len(list((tmp_path / "Drafts").glob("*.md"))) == 2


def test_open_url_and_clipboard():
    runner = FakeRunner()
    actions.run("open_url", {"url": "https://example.com"}, runner)
    actions.run("copy_to_clipboard", {"text": "hello"}, runner)
    assert runner.opened == ["https://example.com"] and runner.copied == ["hello"]


def test_dry_run_touches_nothing(tmp_path):
    runner = Runner(kb_dir=tmp_path, dry_run=True)
    assert "dry run" in actions.run("create_reminder", {"title": "t"}, runner)
    assert "dry run" in actions.run("open_url", {"url": "https://x.io"}, runner)
    assert "dry run" in actions.run("copy_to_clipboard", {"text": "t"}, runner)
    assert "dry run" in actions.run("create_note", {"title": "n", "body": "b"}, runner)
    assert not (tmp_path / "Drafts").exists()


def test_osascript_errors_are_friendly(monkeypatch):
    def fail(*a, **kw):
        return subprocess.CompletedProcess(a, 1, "", "execution error: Not allowed (-1743)")
    monkeypatch.setattr(actions.subprocess, "run", fail)
    with pytest.raises(ActionError, match="Automation"):
        actions.run("create_reminder", {"title": "t"}, Runner())


def test_osascript_timeout(monkeypatch):
    def boom(*a, **kw):
        raise subprocess.TimeoutExpired("osascript", 30)
    monkeypatch.setattr(actions.subprocess, "run", boom)
    with pytest.raises(ActionError, match="did not respond"):
        actions.run("create_reminder", {"title": "t"}, Runner())


def test_no_shell_in_any_runner_call(monkeypatch):
    calls = []
    monkeypatch.setattr(actions.subprocess, "run",
                        lambda *a, **kw: calls.append((a, kw)) or
                        subprocess.CompletedProcess(a, 0, "ok", ""))
    runner = Runner()
    actions.run("create_reminder", {"title": "t"}, runner)
    actions.run("open_url", {"url": "https://x.io"}, runner)
    actions.run("copy_to_clipboard", {"text": "t"}, runner)
    assert calls and all(kw.get("shell") is None for _, kw in calls)
    assert all(isinstance(a[0], list) and a[0][0].startswith("/usr/bin/") for a, _ in calls)


# --- catalogue ------------------------------------------------------------------------------

def test_catalogue_is_draft_only():
    assert set(actions.NAMES) == {"create_reminder", "create_calendar_event", "draft_email",
                                  "create_note", "open_url", "copy_to_clipboard"}
    text = actions.describe_all().lower()
    assert "never sends" in text
    for word in ("send email", "delete", "pay", "transfer", "shell", "run command"):
        assert word not in text


def test_preview_lines():
    lines = actions.preview("draft_email", {"to": ["a@b.io"], "subject": "Hi", "body": "Text"})
    assert lines == ["To: a@b.io", "Subject: Hi", "Body: Text"]
