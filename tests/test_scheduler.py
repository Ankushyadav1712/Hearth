import plistlib
import subprocess
import tomllib
from pathlib import Path

import pytest

from hearth import cli, config, scheduler
from hearth.store import Store
from test_kb import FakeWriterModel, seed


class FakeLaunchctl:
    """Records launchctl invocations and returns a canned result."""

    def __init__(self, returncode=0, stderr=""):
        self.calls = []
        self.returncode = returncode
        self.stderr = stderr

    def __call__(self, args, **kw):
        self.calls.append(args)
        code = self.returncode
        if args[1] == "bootout":       # "not loaded" is normal and ignored
            code = 0 if self.returncode == 0 else 3
        return subprocess.CompletedProcess(args, code, "", self.stderr)

    @property
    def verbs(self):
        return [a[1] for a in self.calls]


@pytest.fixture
def cfg(hearth_home):
    config.write_default()
    return config.parse(tomllib.loads(config.DEFAULT_CONFIG))


# --- plist ----------------------------------------------------------------------------------

def test_plist_contents(cfg, monkeypatch):
    monkeypatch.setattr(scheduler, "python_executable", lambda: "/usr/bin/python3")
    cfg.schedule.hour, cfg.schedule.minute = 4, 30
    data = scheduler.build_plist(cfg)
    assert data["Label"] == "ai.hearth.nightly"
    assert data["ProgramArguments"] == ["/usr/bin/python3", "-m", "hearth", "run", "--scheduled"]
    assert data["StartCalendarInterval"] == {"Hour": 4, "Minute": 30}
    assert data["RunAtLoad"] is False and data["ProcessType"] == "Background"
    assert data["StandardOutPath"].endswith("logs/nightly.log")


def test_plist_carries_hearth_home(cfg, hearth_home):
    assert scheduler.build_plist(cfg)["EnvironmentVariables"]["HEARTH_HOME"] == str(hearth_home)


def test_plist_is_a_user_agent_not_a_daemon(cfg, hearth_home):
    """Hearth must never install anything privileged or anything that wakes the Mac."""
    path = scheduler.plist_path(hearth_home)
    assert "LaunchAgents" in str(path) and "LaunchDaemons" not in str(path)
    data = scheduler.build_plist(cfg)
    assert "UserName" not in data and "RootDirectory" not in data
    text = plistlib.dumps(data).decode().lower()
    for forbidden in ("sudo", "pmset", "root", "wake", "disablesleep"):
        assert forbidden not in text


# --- install / uninstall --------------------------------------------------------------------

def test_install_writes_and_bootstraps(cfg, hearth_home):
    runner = FakeLaunchctl()
    path = scheduler.install(cfg, runner, home=hearth_home)
    assert path == hearth_home / "Library/LaunchAgents/ai.hearth.nightly.plist"
    data = plistlib.loads(path.read_bytes())
    assert data["StartCalendarInterval"] == {"Hour": 3, "Minute": 0}
    assert runner.verbs == ["bootout", "bootstrap"]
    assert runner.calls[-1][2] == scheduler.domain()
    assert scheduler.log_path().parent.exists()
    assert scheduler.installed(hearth_home)


def test_install_falls_back_to_legacy_load(cfg, hearth_home):
    runner = FakeLaunchctl(returncode=5, stderr="bootstrap unavailable")
    calls = []

    def runner_with_load(args, **kw):
        calls.append(args)
        code = 0 if args[1] == "load" else (0 if args[1] == "bootout" else 5)
        return subprocess.CompletedProcess(args, code, "", "nope")

    scheduler.install(cfg, runner_with_load, home=hearth_home)
    assert [a[1] for a in calls] == ["bootout", "bootstrap", "load"]
    assert runner.calls == []


def test_install_raises_when_launchctl_refuses(cfg, hearth_home):
    def refuse(args, **kw):
        return subprocess.CompletedProcess(args, 5, "", "Operation not permitted")

    with pytest.raises(RuntimeError, match="not permitted"):
        scheduler.install(cfg, refuse, home=hearth_home)


def test_uninstall_removes_plist(cfg, hearth_home):
    runner = FakeLaunchctl()
    scheduler.install(cfg, runner, home=hearth_home)
    assert scheduler.uninstall(runner, home=hearth_home) is True
    assert not scheduler.installed(hearth_home)
    assert scheduler.uninstall(runner, home=hearth_home) is False
    assert runner.verbs.count("bootout") == 3


def test_status(cfg, hearth_home):
    assert scheduler.status(FakeLaunchctl(), hearth_home)["installed"] is False
    scheduler.install(cfg, FakeLaunchctl(), home=hearth_home)
    state = scheduler.status(FakeLaunchctl(), hearth_home)
    assert state == {**state, "installed": True, "loaded": True, "hour": 3, "minute": 0}
    assert scheduler.status(FakeLaunchctl(returncode=1), hearth_home)["loaded"] is False


# --- power ----------------------------------------------------------------------------------

@pytest.mark.parametrize("output, on_ac", [
    ("Now drawing from 'AC Power'\n -InternalBattery-0 100%", True),
    ("Now drawing from 'Battery Power'\n -InternalBattery-0 64%", False),
])
def test_power_state(output, on_ac):
    def runner(args, **kw):
        return subprocess.CompletedProcess(args, 0, output, "")
    assert scheduler.power_state(runner).on_ac is on_ac


def test_power_state_unknown_runs_anyway():
    def boom(args, **kw):
        raise OSError("no pmset")
    state = scheduler.power_state(boom)
    assert state.on_ac is True and "unknown" in state.detail


# --- CLI ------------------------------------------------------------------------------------

@pytest.fixture
def fake_model(monkeypatch):
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: FakeWriterModel())


def test_cli_run(hearth_home, fake_model, capsys, monkeypatch):
    docs = hearth_home / "Documents"
    docs.mkdir()
    (docs / "note.md").write_text("A document with enough text to be worth keeping.")
    monkeypatch.setattr("hearth.cards.make",
                        lambda *a, **k: __import__("hearth").cards.MakeResult())
    assert cli.main(["run"]) == 0
    out = capsys.readouterr().out
    assert "starting (qwen3:4b)" in out and "knowledge base:" in out and "cards:" in out


def test_cli_run_skips_on_battery(hearth_home, fake_model, capsys, monkeypatch):
    monkeypatch.setattr(scheduler, "power_state",
                        lambda *a: scheduler.Power(False, "on battery"))
    assert cli.main(["run", "--scheduled"]) == 0
    out = capsys.readouterr().out
    assert "skipped: on battery" in out


def test_cli_run_ignores_power_when_not_scheduled(hearth_home, fake_model, capsys, monkeypatch):
    monkeypatch.setattr(scheduler, "power_state",
                        lambda *a: scheduler.Power(False, "on battery"))
    assert cli.main(["run", "--skip-ingest", "--skip-kb", "--skip-cards"]) == 0
    assert "skipped" not in capsys.readouterr().out


def test_cli_run_reports_model_down(hearth_home, capsys, monkeypatch):
    from hearth.llm import LocalLLMError

    class Down:
        def chat_json(self, *a, **k):
            raise LocalLLMError("Ollama unreachable at x")

    docs = hearth_home / "Documents"
    docs.mkdir()
    (docs / "note.md").write_text("A document with enough text to be worth keeping.")
    monkeypatch.setattr("hearth.llm.OllamaClient", lambda cfg: Down())
    assert cli.main(["run"]) == 1
    assert "Ollama unreachable" in capsys.readouterr().err


def test_cli_schedule_lifecycle(hearth_home, capsys, monkeypatch):
    runner = FakeLaunchctl()
    monkeypatch.setattr(scheduler.subprocess, "run", runner)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: hearth_home))

    assert cli.main(["schedule"]) == 0
    assert "not scheduled" in capsys.readouterr().out

    assert cli.main(["schedule", "install"]) == 0
    out = capsys.readouterr().out
    assert "every day at 03:00" in out and "no root" in out and "never wakes your Mac" in out

    assert cli.main(["schedule"]) == 0
    assert "Scheduled at 03:00" in capsys.readouterr().out

    assert cli.main(["schedule", "uninstall"]) == 0
    assert "removed" in capsys.readouterr().out
    # The fake saw every launchctl call: none reached the user's real launchd.
    assert runner.verbs == ["bootout", "bootstrap", "print", "bootout"]


def test_cli_schedule_install_failure(hearth_home, capsys, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: hearth_home))
    monkeypatch.setattr(scheduler, "install",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("refused")))
    assert cli.main(["schedule", "install"]) == 1
    assert "refused" in capsys.readouterr().err


# --- wipe -----------------------------------------------------------------------------------

@pytest.fixture
def lived_in(hearth_home, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: hearth_home))
    config.write_default()
    with Store() as store:
        seed(store)
    kb_dir = config.load().kb_dir
    (kb_dir / "Topics").mkdir(parents=True)
    (kb_dir / "Topics/Work.md").write_text("# Work\n")
    scheduler.install(config.load(), FakeLaunchctl(), home=hearth_home)
    return kb_dir


def test_wipe_keeps_notes_by_default(lived_in, hearth_home, capsys, monkeypatch):
    monkeypatch.setattr(scheduler.subprocess, "run", FakeLaunchctl())
    monkeypatch.setattr("builtins.input", lambda *_: "wipe")
    assert cli.main(["wipe"]) == 0
    out = capsys.readouterr().out
    assert "will be KEPT" in out
    assert not config.data_dir().exists()
    assert lived_in.exists()
    assert not scheduler.installed(hearth_home)


def test_wipe_with_notes(lived_in, capsys, monkeypatch):
    monkeypatch.setattr(scheduler.subprocess, "run", FakeLaunchctl())
    assert cli.main(["wipe", "--notes", "--yes"]) == 0
    assert not lived_in.exists() and not config.data_dir().exists()


def test_wipe_can_be_cancelled(lived_in, capsys, monkeypatch):
    monkeypatch.setattr(scheduler.subprocess, "run", FakeLaunchctl())
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    assert cli.main(["wipe", "--notes"]) == 0
    assert "Nothing was deleted" in capsys.readouterr().out
    assert config.data_dir().exists() and lived_in.exists()


def test_wipe_with_nothing_to_remove(hearth_home, capsys, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: hearth_home))
    assert cli.main(["wipe", "--yes"]) == 0
    assert "Nothing to remove" in capsys.readouterr().out
