"""The menu-bar app: Hearth at a glance, without a terminal.

Hearth.app is a small SwiftUI program (hearth/native/menubar). It shows whether Hearth is running
and what is waiting, from ~/.hearth/menubar/status.json, which every run and every card change
rewrites (status.py). It holds no macOS permission and never runs Python, a shell or
osascript: the only program it starts is `/bin/launchctl print`, to see whether the nightly job
is loaded. (Why it never runs Python: macOS would hold the app responsible for Python's file
access, and it would need permissions of its own.)

`hearth app install` compiles it on this Mac with the Command Line Tools (nothing downloaded),
signs it ad hoc with the hardened runtime, puts it in ~/.hearth/app (no sudo; `hearth wipe`
removes it) and adds a LaunchAgent, ai.hearth.menubar, that starts it at login and again after a
crash, but not after you quit it. Installing again rebuilds only when the Swift source changed.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import __version__, agents, config

LABEL = "ai.hearth.menubar"
HELPER_LABEL = "ai.hearth.dashboard"    # `hearth serve --background`, started when the menu acts
EXECUTABLE = "HearthMenu"           # not "hearth": the test guard can refuse it by name
MODULE = "Hearth"                   # fixed, with the output name, so builds are byte-identical
MIN_MACOS = 14
SOURCE_DIR = Path(__file__).with_name("native") / "menubar"
APP_PARTS = ("Core", "System", "UI")     # Tests/ and Render/ are for the test suite only
SWIFTC = "/usr/bin/swiftc"
XCODE_SELECT = "/usr/bin/xcode-select"
CODESIGN = "/usr/bin/codesign"
PLUTIL = "/usr/bin/plutil"
COMPILE_TIMEOUT = 600.0
TOOL_TIMEOUT = 60.0
NO_TOOLS = ("no Swift compiler: install Apple's Command Line Tools with "
            "`xcode-select --install`")
LEFTOVER = re.compile(r"\.(build-[0-9a-f]{12}|Hearth\.app\.old-\d+)")


class AppError(RuntimeError):
    """The menu-bar app can't be built or installed; the message says why, in plain words."""


# --- where things are ---------------------------------------------------------------------------

def app_dir() -> Path:
    return config.data_dir() / "app"


def bundle_path() -> Path:
    return app_dir() / "Hearth.app"


def executable_path(bundle: Path | None = None) -> Path:
    return (bundle or bundle_path()) / "Contents" / "MacOS" / EXECUTABLE


def agent_path(home: Path | None = None) -> Path:
    return agents.plist_path(LABEL, home)


def log_path() -> Path:
    return config.data_dir() / "logs" / "menubar.log"


def helper_agent_path(home: Path | None = None) -> Path:
    return agents.plist_path(HELPER_LABEL, home)


def helper_log_path() -> Path:
    return config.data_dir() / "logs" / "dashboard.log"


# --- what gets built ----------------------------------------------------------------------------

def app_sources(root: Path | None = None) -> list[Path]:
    """The app's Swift files, in a fixed order."""
    root = root or SOURCE_DIR
    files = [p for part in APP_PARTS for p in (root / part).glob("*.swift")]
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def arch() -> str:
    return "x86_64" if platform.machine() == "x86_64" else "arm64"


def flags() -> list[str]:
    return ["-O", "-swift-version", "5", "-module-name", MODULE,
            "-target", f"{arch()}-apple-macos{MIN_MACOS}.0"]


def compile_args(output: Path, root: Path | None = None) -> list[str]:
    return [SWIFTC, *flags(), "-o", str(output), *(str(p) for p in app_sources(root))]


def base_info() -> dict:
    """Info.plist, without the source hash (which covers it). No timestamps, so it's the same
    every time."""
    return {
        "CFBundleIdentifier": LABEL,
        "CFBundleName": "Hearth",
        "CFBundleDisplayName": "Hearth",
        "CFBundleExecutable": EXECUTABLE,
        "CFBundlePackageType": "APPL",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleShortVersionString": __version__,
        "CFBundleVersion": __version__,
        "LSUIElement": True,                    # no Dock icon
        "LSMinimumSystemVersion": f"{MIN_MACOS}.0",
    }


def source_hash(root: Path | None = None) -> str:
    """12 hex characters that change whenever the app would come out different: its Swift
    files (names and bytes), Info.plist and the compiler flags."""
    root = root or SOURCE_DIR
    sources = app_sources(root)
    if not sources:
        raise AppError("the menu-bar app's source is missing from this Hearth install")
    digest = hashlib.sha256()
    for path in sources:
        name, data = path.relative_to(root).as_posix().encode(), path.read_bytes()
        digest.update(len(name).to_bytes(8, "big") + name + len(data).to_bytes(8, "big") + data)
    digest.update(plistlib.dumps(base_info(), sort_keys=True))
    digest.update(json.dumps(flags()).encode())
    return digest.hexdigest()[:12]


def info_plist(source: str) -> dict:
    return {**base_info(), "HearthSourceHash": source}


# --- checking ------------------------------------------------------------------------------------

def _private(path: Path, kind) -> bool:
    """A file or folder of this user's (not a link) that nobody else can change."""
    st = os.lstat(path)
    return kind(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022


def trusted(bundle: Path | None = None, runner=None) -> bool:
    """Is the installed app one Hearth built? Every part of it a real file or folder of this
    user's that nobody else can change (no links), in a folder of this user's, and its
    signature intact."""
    bundle = bundle or bundle_path()
    contents = bundle / "Contents"
    try:
        shape = (_private(bundle.parent, stat.S_ISDIR) and _private(bundle, stat.S_ISDIR)
                 and _private(contents, stat.S_ISDIR)
                 and _private(contents / "MacOS", stat.S_ISDIR)
                 and _private(executable_path(bundle), stat.S_ISREG)
                 and _private(contents / "Info.plist", stat.S_ISREG))
    except OSError:
        return False
    if not shape:
        return False
    try:
        check = (runner or subprocess.run)([CODESIGN, "--verify", "--strict", str(bundle)],
                                           capture_output=True, text=True,
                                           timeout=TOOL_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return False
    return check.returncode == 0


def installed_hash(bundle: Path | None = None) -> str | None:
    """The source hash the installed app was built from (read from its Info.plist)."""
    path = (bundle or bundle_path()) / "Contents" / "Info.plist"
    try:
        if not _private(path, stat.S_ISREG):
            return None
    except OSError:
        return None
    value = (agents.read_plist(path) or {}).get("HearthSourceHash")
    return value if isinstance(value, str) else None


def signature(bundle: Path, runner=None) -> dict:
    """What codesign says about the app: its flags, its cdhash, and whether it has
    entitlements (it must not)."""
    run = runner or subprocess.run
    try:
        info = run([CODESIGN, "-d", "--verbose=4", str(bundle)], capture_output=True, text=True,
                   timeout=TOOL_TIMEOUT)
        ents = run([CODESIGN, "-d", "--entitlements", "-", "--xml", str(bundle)],
                   capture_output=True, timeout=TOOL_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise AppError(f"couldn't read the app's signature: {type(e).__name__}") from e
    text = (info.stdout or "") + (info.stderr or "")
    found = re.search(r"flags=0x[0-9a-f]+\(([^)]*)\)", text)
    cdhash = re.search(r"^CDHash=([0-9a-f]+)$", text, re.M)
    return {"flags": found.group(1).split(",") if found else [],
            "cdhash": cdhash.group(1) if cdhash else None,
            "entitlements": bool((ents.stdout or b"").strip())}


def _short_error(stderr: str) -> str:
    """The first compiler error, without the source path, cut to one short line."""
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    first = next((ln for ln in lines if "error:" in ln), lines[0] if lines else "no output")
    return (first.split("error:", 1)[-1].strip() or first)[:160]


def protected_data_dir() -> Path | None:
    """The protected folder (Desktop, Documents, Downloads, iCloud Drive) Hearth's data folder
    is in, if it is: the app would then need a permission to read its status."""
    return config.protected_folder(config.data_dir(), Path.home())


def check_can_build(runner=None) -> None:
    """Refuse early, in plain words, when the app can't be built or used on this Mac."""
    if sys.platform != "darwin":
        raise AppError("the menu-bar app needs macOS")
    version = platform.mac_ver()[0]
    try:
        major = int(version.split(".")[0])
    except ValueError:
        major = 0
    if major < MIN_MACOS:
        raise AppError(f"the menu-bar app needs macOS {MIN_MACOS} or later "
                       f"(this Mac runs {version or 'an unknown version'})")
    folder = protected_data_dir()
    if folder is not None:
        raise AppError(f"Hearth's data folder ({config.data_dir()}) is inside {folder}, which "
                       "macOS protects: the app couldn't read its status without a permission. "
                       "Keep HEARTH_HOME outside Desktop, Documents, Downloads and iCloud Drive.")
    if not Path(SWIFTC).exists():
        raise AppError(NO_TOOLS)
    # Without the Command Line Tools, /usr/bin/swiftc is a stub that pops up an installer
    # dialog; ask xcode-select first, which just answers.
    try:
        tools = (runner or subprocess.run)([XCODE_SELECT, "-p"], capture_output=True,
                                           timeout=TOOL_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise AppError(NO_TOOLS) from e
    if tools.returncode != 0:
        raise AppError(NO_TOOLS)


# --- building -------------------------------------------------------------------------------------

def build(stage: Path, runner=None, root: Path | None = None) -> Path:
    """Compile, describe and sign the app in `stage` (a private, empty folder). Returns the
    bundle. Raises AppError; the caller removes the stage either way."""
    run = runner or subprocess.run
    # Hashed before compiling and checked after: a source that changes during the build (a
    # `git pull` landing mid-compile) must not be recorded as what the app was built from.
    source = source_hash(root)
    bundle = stage / "Hearth.app"
    macos = bundle / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    for folder in (bundle, bundle / "Contents", macos):
        os.chmod(folder, 0o755)
    executable = macos / EXECUTABLE

    try:
        proc = run(compile_args(executable, root), capture_output=True, text=True,
                   timeout=COMPILE_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise AppError("couldn't build the menu-bar app: the compiler timed out") from e
    except OSError as e:
        raise AppError(f"couldn't run the Swift compiler: {type(e).__name__}") from e
    if proc.returncode != 0:
        raise AppError(f"couldn't build the menu-bar app: {_short_error(proc.stderr)}")
    if not executable.is_file() or executable.stat().st_size == 0:
        raise AppError("couldn't build the menu-bar app: the compiler wrote nothing")
    os.chmod(executable, 0o755)

    if source_hash(root) != source:
        raise AppError("the app's source changed while it was being built; "
                       "run `hearth app install` again")
    plist = bundle / "Contents" / "Info.plist"
    plist.write_bytes(plistlib.dumps(info_plist(source), sort_keys=True))
    os.chmod(plist, 0o644)

    steps = [
        ("Info.plist", [PLUTIL, "-lint", str(plist)]),
        ("signing", [CODESIGN, "--force", "--sign", "-", "--options", "runtime",
                     "--timestamp=none", "--identifier", LABEL, str(bundle)]),
        ("the signature", [CODESIGN, "--verify", "--strict", str(bundle)]),
    ]
    for what, args in steps:
        try:
            done = run(args, capture_output=True, text=True, timeout=TOOL_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            raise AppError(f"couldn't check {what}: {type(e).__name__}") from e
        if done.returncode != 0:
            detail = ((done.stderr or done.stdout or "").strip().splitlines() or ["failed"])[-1]
            raise AppError(f"{what} failed: {detail[:160]}")
    signed = signature(bundle, runner)
    if "runtime" not in signed["flags"] or signed["entitlements"]:
        raise AppError("the app's signature isn't what Hearth expects "
                       "(hardened runtime, no entitlements)")
    return bundle


def _remove(path: Path) -> None:
    """Delete a file, a link (never what it points at) or a folder."""
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def _swap(new: Path, bundle: Path) -> None:
    """Put the new app in place: the old one is renamed aside first and deleted after, so
    there is always one whole app, never half of each."""
    old = bundle.with_name(f".Hearth.app.old-{os.getpid()}")
    if os.path.lexists(bundle):
        if os.path.lexists(old):
            _remove(old)
        os.rename(bundle, old)
    os.rename(new, bundle)
    if os.path.lexists(old):
        _remove(old)


def _remove_leftovers(folder: Path) -> None:
    """Delete stages and old apps left by an install that was killed. Only old ones: a younger
    one may be another install's."""
    cutoff = time.time() - COMPILE_TIMEOUT
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for path in entries:
        try:
            if LEFTOVER.fullmatch(path.name) and os.lstat(path).st_mtime < cutoff:
                _remove(path)
        except OSError:
            pass


def build_agent() -> dict:
    """The LaunchAgent that starts the app at login. KeepAlive only after a crash (so Quit
    means quit, and a missing binary never loops), at most every 30 s; the GUI session only.
    Every path is absolute: launchd doesn't start jobs from your shell's folder."""
    home = config.data_dir().absolute()
    data = {
        "Label": LABEL,
        "ProgramArguments": [str(home / "app" / "Hearth.app" / "Contents" / "MacOS" / EXECUTABLE)],
        "RunAtLoad": True,
        "KeepAlive": {"Crashed": True},
        "ThrottleInterval": 30,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
        "WorkingDirectory": str(home),
        "StandardOutPath": str(home / "logs" / "menubar.log"),
        "StandardErrorPath": str(home / "logs" / "menubar.log"),
    }
    if os.environ.get("HEARTH_HOME"):
        data["EnvironmentVariables"] = {"HEARTH_HOME": str(config.home_dir().absolute())}
    return data


def build_helper_agent() -> dict:
    """The LaunchAgent for the menu's helper (`hearth serve --background`): started only when
    the menu asks (launchctl kickstart), never at login and never kept alive; it exits by itself
    after 10 idle minutes. It runs as the same Python as the nightly job, so it has the
    permissions you gave that one, and the app needs none. It starts in ~/.hearth, not in the
    repo's folder, and gets the PATH and HEARTH_HOME the nightly job gets."""
    from . import scheduler

    home = config.data_dir().absolute()
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")}
    if os.environ.get("HEARTH_HOME"):
        env["HEARTH_HOME"] = str(config.home_dir().absolute())
    return {
        "Label": HELPER_LABEL,
        "ProgramArguments": [scheduler.python_executable(), "-m", "hearth", "serve",
                             "--background"],
        "RunAtLoad": False,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
        "WorkingDirectory": str(home),
        "EnvironmentVariables": env,
        "StandardOutPath": str(home / "logs" / "dashboard.log"),
        "StandardErrorPath": str(home / "logs" / "dashboard.log"),
    }


# --- install, remove, look ------------------------------------------------------------------------

@dataclass
class Installed:
    bundle: Path
    agent: Path
    built: bool             # False: the installed app was already up to date
    seconds: float
    helper_problem: str | None = None    # its helper's login item couldn't be loaded


def install(force: bool = False, runner=None, home: Path | None = None,
            root: Path | None = None) -> Installed:
    """Build the app if it isn't installed, trusted and up to date (or `force`), put it in
    place, and (re)load its LaunchAgent, which starts it. Raises AppError or RuntimeError
    (launchctl)."""
    from . import status

    started = time.monotonic()
    check_can_build(runner)
    folder = app_dir()
    config.ensure_private_dir(config.data_dir())
    config.ensure_private_dir(folder)
    _remove_leftovers(folder)
    bundle = bundle_path()
    wanted = source_hash(root)
    built = False
    if force or not (trusted(bundle, runner) and installed_hash(bundle) == wanted):
        stage = folder / f".build-{secrets.token_hex(6)}"
        stage.mkdir(mode=0o700)
        try:
            _swap(build(stage, runner, root), bundle)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        built = True
    log_path().parent.mkdir(parents=True, exist_ok=True)
    # The helper first, so it's there when the app first asks for it. If launchd won't load
    # it, the app is still set up (it shows everything; acting waits for the helper).
    helper = helper_agent_path(home)
    agents.write_plist(helper, build_helper_agent())
    try:
        agents.load(helper, HELPER_LABEL, runner)
        helper_problem = None
    except RuntimeError as e:
        helper_problem = f"{HELPER_LABEL}: {e}"
    agent = agent_path(home)
    agents.write_plist(agent, build_agent())
    try:
        agents.load(agent, LABEL, runner)
    except RuntimeError as e:
        also = f"; {helper_problem}" if helper_problem else ""
        raise RuntimeError(f"{LABEL}: {e}{also}") from e
    status.refresh()
    return Installed(bundle, agent, built, time.monotonic() - started, helper_problem)


def uninstall(runner=None, home: Path | None = None) -> bool:
    """Stop the app and its helper and remove them, their LaunchAgents and the status folder.
    The nightly job is left alone. Returns whether there was anything to remove."""
    from . import status

    agents.unload(LABEL, runner)
    agents.unload(HELPER_LABEL, runner)
    removed = False
    for path in (agent_path(home), helper_agent_path(home), app_dir()):
        if os.path.lexists(path):
            _remove(path)
            removed = True
    if os.path.lexists(status.status_dir()):
        _remove(status.status_dir())       # Hearth writes it again at its next run
    return removed


def installed(home: Path | None = None) -> bool:
    return any(os.path.lexists(p) for p in (bundle_path(), agent_path(home),
                                            helper_agent_path(home)))


def app_status(runner=None, home: Path | None = None) -> dict:
    """Is the app installed, one Hearth built, up to date, and is its LaunchAgent loaded?
    Read-only."""
    bundle = bundle_path()
    out = {"installed": os.path.lexists(bundle), "agent": os.path.lexists(agent_path(home)),
           "helper": os.path.lexists(helper_agent_path(home)), "trusted": None,
           "current": None, "loaded": None, "helper_loaded": None, "bundle": str(bundle),
           "log": str(log_path())}
    if out["installed"]:
        out["trusted"] = trusted(bundle, runner)
        try:
            out["current"] = installed_hash(bundle) == source_hash()
        except (OSError, AppError):
            out["current"] = None
    if out["agent"]:
        out["loaded"] = agents.loaded(LABEL, runner)
    if out["helper"]:
        out["helper_loaded"] = agents.loaded(HELPER_LABEL, runner)
    return out


def open_app(runner=None, home: Path | None = None) -> bool:
    """Start the app now (after Quit, say). False when it isn't installed."""
    if agents.kickstart(LABEL, runner):
        return True
    agent = agent_path(home)
    if not os.path.lexists(agent) or not os.path.lexists(bundle_path()):
        return False
    agents.load(agent, LABEL, runner)                # RunAtLoad starts it
    return True
