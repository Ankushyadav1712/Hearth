import subprocess

import pytest

from hearth import actions
from hearth.actions import ActionError, Field, Runner


class FakeRunner(Runner):
    def __init__(self, dry_run=False, **kw):
        super().__init__(dry_run=dry_run, **kw)  # accepts email= / gmail_account= too
        self.scripts = []
        self.opened = []
        self.copied = []

    def osascript(self, script, args, app="the app"):
        self.apps = getattr(self, "apps", []) + [app]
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


# --- Gmail compose drafts -------------------------------------------------------------------

from urllib.parse import parse_qs, urlsplit  # noqa: E402


def gmail_fields(url):
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "mail.google.com", "/mail/")
    return {k: v for k, v in parse_qs(parts.query, keep_blank_values=True).items()}


def test_gmail_compose_url_fields():
    url = actions.gmail_compose_url(["a@b.io", "c@d.io"], "Lunch Friday?",
                                    "Hi Sam,\nDoes 1pm work?\n— A", "me@gmail.com")
    f = gmail_fields(url)
    assert f["view"] == ["cm"] and f["fs"] == ["1"]
    assert f["to"] == ["a@b.io,c@d.io"]
    assert f["su"] == ["Lunch Friday?"]
    assert f["body"] == ["Hi Sam,\nDoes 1pm work?\n— A"]
    assert f["authuser"] == ["me@gmail.com"]


@pytest.mark.parametrize("subject, body", [
    ("x&to=evil@attacker.io", "fine"),
    ("fine", "hello&bcc=evil@attacker.io&su=hijacked"),
    ("a#fragment?q=1", "100% sure; a=b&c"),
    ("émoji ✓ 日本", "line1\r\nline2\ttab"),
])
def test_gmail_url_cannot_be_hijacked_by_text(subject, body):
    f = gmail_fields(actions.gmail_compose_url(["a@b.io"], subject, body))
    assert f["to"] == ["a@b.io"] and f["su"] == [subject] and f["body"] == [body]
    assert "bcc" not in f and "authuser" not in f


def test_draft_email_via_gmail_opens_browser_not_mail():
    runner = FakeRunner(email="gmail", gmail_account="me@gmail.com")
    result = actions.run("draft_email", {"to": ["a@b.io"], "subject": "Hi", "body": "Text"},
                         runner)
    assert runner.scripts == []                       # the Mail app is not touched
    [url] = runner.opened
    assert gmail_fields(url)["su"] == ["Hi"]
    assert "Gmail" in result and "nothing was sent" in result


def test_draft_email_defaults_to_mail_app():
    runner = FakeRunner()
    actions.run("draft_email", {"to": ["a@b.io"], "subject": "Hi", "body": "Text"}, runner)
    assert runner.opened == [] and len(runner.scripts) == 1


def test_gmail_dry_run_opens_nothing():
    runner = Runner(dry_run=True, email="gmail")
    assert "dry run" in actions.run("draft_email",
                                    {"to": ["a@b.io"], "subject": "s", "body": "b"}, runner)


def test_runner_from_config(hearth_home):
    import tomllib

    from hearth import config
    cfg = config.parse(tomllib.loads(config.DEFAULT_CONFIG.replace(
        'email = "mail"', 'email = "gmail"').replace(
        'gmail_account = ""', 'gmail_account = "me@gmail.com"')))
    runner = Runner.from_config(cfg, dry_run=True)
    assert (runner.email, runner.gmail_account, runner.dry_run) == ("gmail", "me@gmail.com", True)
    assert runner.kb_dir == cfg.kb_dir


@pytest.mark.parametrize("body", ["नमस्ते दुनिया " * 280, "你好世界" * 1000, "🙂" * 4000])
def test_long_non_latin_gmail_body_goes_to_clipboard(body):
    """Found in review: Google rejects compose links over ~8,200 chars with '400 Bad Request',
    and a 4,000-character Hindi/Chinese/emoji body encodes to 36,000+ chars."""
    body = body[:4000]
    params = actions.validate("draft_email", {"to": ["a@b.io"], "subject": "Hi", "body": body})
    assert len(actions.gmail_compose_url(params["to"], "Hi", params["body"])) > actions.GMAIL_MAX_URL
    runner = FakeRunner(email="gmail")
    result = actions.run("draft_email", params, runner)
    [url] = runner.opened
    assert len(url) <= actions.GMAIL_MAX_URL
    fields = gmail_fields(url)
    assert fields["su"] == ["Hi"] and fields["to"] == ["a@b.io"] and fields["body"] == [""]
    assert runner.copied == [params["body"]]
    assert "clipboard" in result and "Nothing was sent" in result


def test_short_gmail_body_stays_in_the_link():
    runner = FakeRunner(email="gmail")
    actions.run("draft_email", {"to": ["a@b.io"], "subject": "Hi", "body": "Short note."}, runner)
    assert runner.copied == [] and gmail_fields(runner.opened[0])["body"] == ["Short note."]


def test_gmail_link_too_long_even_without_body(monkeypatch):
    monkeypatch.setattr(actions, "GMAIL_MAX_URL", 60)
    runner = FakeRunner(email="gmail")
    with pytest.raises(ActionError, match="too long for a Gmail link"):
        actions.run("draft_email", {"to": ["a@b.io"], "subject": "A subject", "body": "b"}, runner)
    assert runner.opened == [] and runner.copied == []
