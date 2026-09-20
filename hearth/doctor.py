"""`hearth doctor`: read-only health checks. Never changes system settings."""

from __future__ import annotations

import os
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import config
from .sources.base import fda_app

OK, WARN, FAIL = "ok", "warn", "fail"

MIN_FREE_GB = 5.0  # room for the default ~2.5 GB model plus working space


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""


def check_python() -> Check:
    v = sys.version_info
    if v >= (3, 11):
        return Check("Python", OK, platform.python_version())
    return Check("Python", FAIL, platform.python_version(), "Hearth needs Python 3.11+.")


def check_platform() -> Check:
    if sys.platform != "darwin":
        return Check("Platform", WARN, sys.platform,
                     "Only the files source works outside macOS.")
    arch = platform.machine()
    status = OK if arch == "arm64" else WARN
    fix = "" if status == OK else "Apple Silicon is strongly recommended for local models."
    return Check("Platform", status, f"macOS {platform.mac_ver()[0]} ({arch})", fix)


def check_data_dir() -> Check:
    d = config.data_dir()
    if not d.exists():
        return Check("Data dir", FAIL, f"{d} missing", "Run `hearth init`.")
    mode = stat.S_IMODE(d.stat().st_mode)
    if mode & 0o077:
        return Check("Data dir", WARN, f"{d} is mode {oct(mode)}", f"chmod 700 {d}")
    return Check("Data dir", OK, f"{d} (private)")


def check_config() -> tuple[Check, config.Config | None]:
    path = config.config_path()
    if not path.exists():
        return Check("Config", WARN, "not found, using defaults", "Run `hearth init`."), config.load()
    try:
        cfg = config.load(path)
    except config.ConfigError as e:
        return Check("Config", FAIL, str(e), f"Edit {path}."), None
    enabled = [n for n in config.SOURCE_NAMES if cfg.source(n).enabled]
    cloud = "cloud ON for " + ", ".join(cfg.cloud.tasks) if cfg.cloud.enabled else "cloud off"
    detail = f"sources: {', '.join(enabled) or 'none'}; {cloud}"
    try:
        text = config.read_config_text(path, newline="")      # same reading as the update
        _, missing, _ = config.update_text(text)                 # only what update can add
    except config.ConfigError:
        missing = []
    if missing:
        names = ", ".join(m.describe() for m in missing[:4]) + (" …" if len(missing) > 4 else "")
        return Check("Config", WARN, f"{detail}; {len(missing)} newer setting(s) not in your "
                     f"file: {names}",
                     "Run `hearth config update` to add them (your values stay as they are)."), cfg
    return Check("Config", OK, detail), cfg


def check_ollama(cfg: config.Config, client: httpx.Client | None = None) -> list[Check]:
    client = client or httpx.Client(timeout=3, trust_env=False)    # same as OllamaClient
    url = cfg.local.url.rstrip("/")
    try:
        r = client.get(f"{url}/api/tags")
        r.raise_for_status()
        models = [m.get("name", "") for m in r.json().get("models", [])]
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        installed = shutil.which("ollama") is not None
        fix = ("Start it with `ollama serve` (or open the Ollama app)." if installed
               else "Install with `brew install ollama`, then `ollama serve`.")
        return [Check("Ollama", FAIL, f"not reachable at {url}", fix)]

    checks = [Check("Ollama", OK, f"running at {url}")]
    wanted = cfg.local.model
    names = set(models) | {m.removesuffix(":latest") for m in models}
    if wanted in names:
        checks.append(Check("Local model", OK, wanted))
    else:
        checks.append(Check("Local model", FAIL, f"{wanted} not pulled",
                            f"Run `ollama pull {wanted}`."))
    if cfg.source("images").enabled:
        checks.append(check_image_model(cfg, names))
    return checks


def check_image_model(cfg: config.Config, pulled: set[str]) -> Check:
    """Optional: without it, images with little text (photos, diagrams) are passed over."""
    wanted = cfg.local.vision_model.strip()
    if not wanted:
        return Check("Image model", WARN, "off ([llm.local] vision_model is empty)",
                     "Images with little text are passed over. Set vision_model = "
                     "\"gemma3:4b\" and pull it to describe them.")
    names = {n.casefold() for n in pulled}              # Ollama ignores case
    if {wanted.casefold(), wanted.casefold().removesuffix(":latest")} & names:
        return Check("Image model", OK, wanted)
    return Check("Image model", WARN, f"{wanted} not pulled",
                 f"Images with little text are passed over until you run `ollama pull {wanted}` "
                 "(about 3.3 GB for gemma3:4b).")


def check_text_recognition(cfg: config.Config) -> Check | None:
    """The images source reads text with a helper compiled on this Mac. Read-only: this never
    builds it, only says whether it can be built."""
    if not cfg.source("images").enabled:
        return None
    from . import ocr
    if sys.platform != "darwin":
        return Check("Text recognition", FAIL, "needs macOS", "Turn off [sources.images].")
    engine = ocr.OcrEngine()
    try:
        built = engine.binary_path().is_file()
    except OSError:
        return Check("Text recognition", FAIL, "the OCR helper's source is missing",
                     "Reinstall Hearth.")
    if built:
        return Check("Text recognition", OK, "Apple Vision (helper built)")
    try:
        tools = subprocess.run([ocr.XCODE_SELECT, "-p"], capture_output=True, timeout=10)
        ready = Path(ocr.SWIFTC).exists() and tools.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ready = False
    if not ready:
        return Check("Text recognition", FAIL, "no Swift compiler",
                     "Install Apple's Command Line Tools: `xcode-select --install`.")
    return Check("Text recognition", OK,
                 "Apple Vision (the helper is built on first use, about 20 s)")


def check_disk(path: Path | None = None) -> Check:
    usage = shutil.disk_usage(path or config.home_dir())
    free_gb = usage.free / 1e9
    detail = f"{free_gb:.1f} GB free"
    if free_gb < MIN_FREE_GB:
        return Check("Disk", WARN, detail,
                     f"Free at least {MIN_FREE_GB:.0f} GB for the local model and data.")
    return Check("Disk", OK, detail)


# Reading this directory requires Full Disk Access; it exists on every Mac.
FDA_PROBE = "Library/Application Support/com.apple.TCC"


def check_full_disk_access(cfg: config.Config, home: Path | None = None) -> Check:
    needs = [n for n in config.PROTECTED_SOURCES if cfg.source(n).enabled]
    probe = (home or config.home_dir()) / FDA_PROBE
    try:
        os.listdir(probe)
        granted = True
    except PermissionError:
        granted = False
    except FileNotFoundError:
        return Check("Full Disk Access", WARN, "could not determine (probe path missing)")

    if granted:
        return Check("Full Disk Access", OK, "granted")
    if not needs:
        return Check("Full Disk Access", OK,
                     "not granted (not needed: no source that needs it is enabled)")
    return Check(
        "Full Disk Access", FAIL,
        f"not granted, but needed for: {', '.join(needs)}",
        f"System Settings → Privacy & Security → Full Disk Access → enable {fda_app()}, "
        "then restart it. Hearth never changes this for you.",
    )


def check_power() -> Check:
    if sys.platform != "darwin":
        return Check("Power", OK, "n/a")
    try:
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return Check("Power", WARN, "could not read power state")
    source = "AC power" if "AC Power" in out else "battery"
    return Check("Power", OK, f"on {source} (nightly runs require AC by default)")


def check_nightly(cfg: config.Config, store=None, live: dict | None = None,
                  now: float | None = None) -> Check:
    """Is the nightly run happening? Read-only: the job's state and the recorded runs."""
    import time

    from . import scheduler, status

    live = live if live is not None else scheduler.status()
    if not live["installed"]:
        return Check("Nightly run", WARN, "not scheduled", "Run `hearth schedule install`.")
    if not live["loaded"]:
        return Check("Nightly run", FAIL, "installed but not loaded, so it won't run",
                     "Run `hearth schedule install`.")
    now = time.time() if now is None else now

    def last(s):
        return s.last_run(statuses=status.SUCCESS), s.last_run(origin="nightly")

    if store is not None:
        success, nightly = last(store)
    else:
        try:
            success, nightly = _read_runs()
        except (sqlite3.Error, OSError) as e:
            return Check("Nightly run", FAIL, f"state.db can't be read ({type(e).__name__})",
                         f"Check {config.db_path()}: it may be from a newer Hearth, damaged, "
                         "or busy with another process.")
    when = (success or {}).get("finished_at")
    if not isinstance(when, (int, float)):
        when = None                          # odd data in the database: treat as no run
    if when is None or now - when > status.OVERDUE:
        why = status._run_view(nightly) or {}
        reason = why.get("reason") or why.get("status")
        detail = ("loaded, but no successful run yet" if when is None else
                  f"loaded, but the last successful run was {status._ago(now - when)} ago")
        return Check("Nightly run", WARN, detail + (f" (last nightly attempt: {reason})"
                                                    if reason else ""),
                     "See `hearth status`; `hearth run` runs one now.")
    return Check("Nightly run", OK, f"loaded; last successful run {status._ago(now - when)} ago")


def _read_runs() -> tuple[dict | None, dict | None]:
    """The last successful run and the last nightly attempt, read without opening the Store:
    doctor never upgrades or writes the database, and a newer, locked or damaged one is
    reported, not raised."""
    from . import status

    path = config.db_path()
    if not path.exists():
        return None, None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
        order = " ORDER BY COALESCE(finished_at, started_at) DESC, id DESC LIMIT 1"
        ok = ",".join(f"'{s}'" for s in status.SUCCESS)
        success = conn.execute(f"SELECT * FROM runs WHERE finished_at IS NOT NULL AND "
                               f"status IN ({ok})" + order).fetchone()
        nightly = (conn.execute("SELECT * FROM runs WHERE finished_at IS NOT NULL AND "
                                "origin='nightly'" + order).fetchone()
                   if "origin" in cols else None)
        return (dict(success) if success else None), (dict(nightly) if nightly else None)
    finally:
        conn.close()


def check_menubar(runner=None, home: Path | None = None) -> Check:
    """The menu-bar app, if you installed it: one Hearth built, up to date, starting at login.
    Read-only (codesign --verify, launchctl print)."""
    from . import menubar

    state = menubar.app_status(runner, home)
    if not state["installed"] and not state["agent"]:
        return Check("Menu-bar app", OK, "not installed (optional: `hearth app install`)")
    if not state["installed"]:
        return Check("Menu-bar app", WARN, "its login item is there but the app is missing",
                     "Run `hearth app install`.")
    if not state["trusted"]:
        return Check("Menu-bar app", WARN,
                     "the installed app isn't one Hearth built, or its signature is broken",
                     "Run `hearth app install --force`.")
    if state["current"] is False:
        return Check("Menu-bar app", WARN, "out of date", "Run `hearth app install`.")
    if not state["agent"] or state["loaded"] is False:
        return Check("Menu-bar app", WARN, "installed, but it won't start at login",
                     "Run `hearth app install`.")
    if not state["helper"]:
        return Check("Menu-bar app", WARN, "installed, but it can't run cards (its helper "
                     "isn't set up)", "Run `hearth app install`.")
    if state["helper_loaded"] is False:
        return Check("Menu-bar app", WARN, "installed, but it can't run cards (its helper "
                     "isn't loaded)", "If it's switched off in System Settings → General → "
                     "Login Items & Extensions, switch it on; then `hearth app install`.")
    return Check("Menu-bar app", OK, "installed and up to date")


def check_kb_dir(cfg: config.Config) -> Check:
    kb = cfg.kb_dir
    if kb.exists():
        writable = os.access(kb, os.W_OK)
        return Check("Knowledge base", OK if writable else FAIL, str(kb),
                     "" if writable else f"Make {kb} writable.")
    return Check("Knowledge base", OK, f"{kb} (will be created on first build)")


def run_all() -> list[Check]:
    checks = [check_python(), check_platform(), check_data_dir()]
    cfg_check, cfg = check_config()
    checks.append(cfg_check)
    if cfg is None:
        return checks
    checks += check_ollama(cfg)
    if (ocr_check := check_text_recognition(cfg)) is not None:
        checks.append(ocr_check)
    rest = [("Disk", check_disk), ("Full Disk Access", lambda: check_full_disk_access(cfg)),
            ("Power", check_power), ("Nightly run", lambda: check_nightly(cfg)),
            ("Menu-bar app", check_menubar), ("Knowledge base", lambda: check_kb_dir(cfg))]
    for name, check in rest:
        try:
            checks.append(check())
        except Exception as e:  # noqa: BLE001 - one broken check must not hide the others
            checks.append(Check(name, FAIL, f"this check itself failed ({type(e).__name__})",
                                "Please report it."))
    return checks
