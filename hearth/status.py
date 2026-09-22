"""Is Hearth running? The status document, and the warnings that follow from it.

`snapshot()` gathers facts from Hearth's own records: the last runs and how they went, the
nightly job's plist, counts, and whether a run is going right now. `write()` publishes it to
~/.hearth/menubar/status.json (mode 0600, replaced atomically) for the menu-bar app; every run
refreshes it at each step. `assess()` adds the warnings that depend on the clock or on
something being alive (is the job loaded, is a run overdue), given those live facts: the menu
bar and `hearth status` both use the same rules.

Counts and statuses, plus the waiting cards (so the menu bar can show and confirm them): never
item titles or summaries, note text, egress previews or log lines. Never reads inside the notes
folder and never touches a data source.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, agents, config, runlock, scheduler
from .store import Store

SCHEMA = 1
OVERDUE = 26 * 3600            # no successful run of any kind for this long
NIGHTLY_MISSING = 50 * 3600    # the nightly job hasn't even tried for this long
CRASH_GRACE = 300              # nightly.log written this long after the last recorded attempt
WAKE_GRACE = 180               # launchd runs a missed 03:00 job at wake: give it a moment
STUCK_AFTER = 600              # a card claimed this long ago never finished (cards.STUCK_AFTER)
SUCCESS = ("ok", "partial")
MAX_CARDS = 20
LEVELS = {"error": 0, "warn": 1, "info": 2}


def status_dir() -> Path:
    return config.data_dir() / "menubar"


def status_path() -> Path:
    return status_dir() / "status.json"


# --- the snapshot --------------------------------------------------------------------------

def _run_view(row: dict | None) -> dict | None:
    """A run as published: origin, times, status, a reason, the counts-only summary."""
    if not row:
        return None
    try:
        counters = json.loads(row.get("counters") or "{}")
    except ValueError:
        counters = {}
    if not isinstance(counters, dict):
        counters = {}
    problems = counters.get("problems") if isinstance(counters.get("problems"), dict) else {}
    reason = counters.get("reason") or next(iter(problems.values()), None)
    summary = counters.get("summary") if isinstance(counters.get("summary"), list) else []
    return {"origin": row.get("origin") or "", "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"), "status": row.get("status"),
            "reason": reason if isinstance(reason, str) else None,
            "summary": [line for line in summary if isinstance(line, str)],
            "problems": {k: v for k, v in problems.items()
                         if isinstance(k, str) and isinstance(v, str)}}


def _schedule(cfg: config.Config) -> dict:
    path = scheduler.plist_path()
    info = {"installed": os.path.lexists(path), "plist_mtime": None, "hour": None,
            "minute": None, "require_ac_power": cfg.schedule.require_ac_power}
    if info["installed"]:
        try:
            info["plist_mtime"] = path.stat().st_mtime
        except OSError:
            pass
        # A damaged or odd plist: installed, time unknown.
        info["hour"], info["minute"] = scheduler.start_time(agents.read_plist(path))
    return info


def _hotkey(cfg: config.Config) -> dict | None:
    """The key that opens the panel, as the app needs it: a key code, Carbon's modifier mask,
    and the combination written out. None when no key is set, which is the default — Hearth
    takes a key only when asked for one. The app checks all of it again before registering."""
    from . import hotkey

    if not cfg.sidekick.key:
        return None
    try:
        return hotkey.parse(cfg.sidekick.key)
    except hotkey.BadKey:
        return None            # `hearth doctor` says what is wrong with it; the app just sees none


def _kb(cfg: config.Config) -> dict:
    kb = cfg.kb_dir
    protected = config.protected_folder(kb) is not None
    try:
        exists = kb.is_dir()
    except OSError:
        exists = False
    return {"path": str(kb), "exists": exists, "protected": protected}


def snapshot(cfg: config.Config, store: Store, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    schedule = _schedule(cfg)
    active = runlock.holder()
    last = store.last_run()
    nightly = store.last_run(origin="nightly")
    success = store.last_run(statuses=SUCCESS)
    before_f1 = store.last_run(origin="")
    # What the last runs that actually ran found: a skipped night checks nothing, and an
    # interrupted run may not have got as far, so neither hides a model that's down or a
    # source the nightly job couldn't read.
    last_real = store.last_run(exclude=("skipped", "interrupted"))
    nightly_real = store.last_run(origin="nightly", exclude=("skipped", "interrupted"))
    last_attempt = store.last_run(exclude=("skipped",))
    # The nightly job's clock starts from its last attempt, or (just after upgrading, or after
    # installing the job) from the newest run recorded before runs had an origin, or the plist.
    bases = [x for x in ((nightly or {}).get("started_at"),
                         (before_f1 or {}).get("finished_at"), schedule["plist_mtime"]) if x]
    # Runs still marked running whose process is gone (the one running now aside).
    active_pid = (active or {}).get("pid")
    stale = [r for r in store.running_runs()
             if not r.get("pid") or (r["pid"] != active_pid and not _alive(r["pid"]))]
    # And the newest attempt, if it was interrupted (marked so by a later skip or run): news
    # until a run gets through.
    if last_attempt and last_attempt.get("status") == "interrupted":
        stale.append(last_attempt)

    attention = []
    last_view = _run_view(last)
    real_view = _run_view(last_real)
    if real_view and real_view["status"] == "model-down":
        attention.append({"id": "model-down", "level": "error",
                          "text": "The last run stopped: the local model was unavailable.",
                          "fix": "Start Ollama (`brew services start ollama`), then run again."})
    # Problems a run under launchd had (the nightly job): a terminal run's belong to that
    # terminal, which has permissions of its own.
    for name, reason in (_run_view(nightly_real) or {}).get("problems", {}).items():
        if name in config.SOURCE_NAMES:
            attention.append({"id": f"source:{name}", "level": "warn",
                              "text": f"{name}: {reason}", "fix": ""})

    return {
        "schema": SCHEMA,
        "generated_at": now,
        "hearth_version": __version__,
        "app_source": _app_source(),
        "kb": _kb(cfg),
        "hotkey": _hotkey(cfg),
        "schedule": schedule,
        "run": {
            "active": ({"pid": active.get("pid"), "origin": active.get("origin"),
                        "step": active.get("step"), "since": active.get("started_at")}
                       if active is not None else None),
            "last": last_view,
            "last_success_at": (success or {}).get("finished_at"),
            "last_nightly": _run_view(nightly),
            "nightly_base_at": max(bases) if bases else None,
            "interrupted": len(stale),
            "interrupted_at": max((r["started_at"] for r in stale), default=None),
        },
        "attention": attention,
        "cards": _cards(cfg, store, now),   # listing marks expired cards: same clock as counts
        "counts": store.counts(now),
        # Cards taken for running: ids and times only, so a stuck one can be pointed out.
        "claimed": [{"id": c["id"], "claimed_at": c.get("claimed_at")}
                    for c in store.list_cards("approved", now=now)],
    }


def _app_source() -> str | None:
    """The source hash the menu-bar app would be built from now: the app compares it with its
    own and says when `hearth app install` would bring it up to date."""
    from . import menubar

    try:
        return menubar.source_hash()
    except (OSError, menubar.AppError):
        return None


def _cards(cfg: config.Config, store: Store, now: float | None = None) -> list[dict]:
    """The newest waiting cards as the menu bar shows them: cleaned text, what will happen,
    where a link really goes, and the digest the user confirms."""
    from . import actions, cards
    from .pipeline import SOURCE_LABELS

    runner = actions.Runner.from_config(cfg)
    out = []
    for card in store.list_cards("pending", now=now)[:MAX_CARDS]:
        try:
            name, params = card["action_type"], card["params"]
            preview = [line.partition(": ") for line in actions.preview(name, params)]
            origins = []
            for ref in card.get("sources") or []:
                label = SOURCE_LABELS.get(str(ref).partition(":")[0])
                if label and label not in origins:
                    origins.append(label)
            out.append({
                "id": card["id"],
                "title": actions.clean_text(card["title"] or ""),
                "why": actions.clean_text(card["why"] or ""),
                "action": name,
                "verb": actions.verb(name),
                "preview": [[label, value] for label, _, value in preview],
                "consequence": actions.consequence(name, params, runner),
                "link_host": (actions.link_host(params.get("url", ""))
                              if name == "open_url" else None),
                "from": origins,
                "created_at": card["created_at"],
                "expires_at": card["expires_at"],
                "confirm": cards.confirm_digest(card, runner),
            })
        except (actions.ActionError, KeyError, TypeError, ValueError):
            continue                     # a malformed card isn't offered for confirming
    return out


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError,):
        return True
    except (OSError, OverflowError, ValueError):
        return False
    return True


# --- live warnings -------------------------------------------------------------------------

def _ago(seconds: float) -> str:
    hours = seconds / 3600
    return f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.0f} days"


def assess(snap: dict, job_loaded: bool | None, now: float, woke_at: float | None = None,
           log_mtime: float | None = None) -> list[dict]:
    """Warnings for the snapshot, given what can only be known live: whether the nightly job
    is loaded (None when there's no plist), when the Mac last woke, when nightly.log last
    changed. Error first, then warn, then info."""
    out = list(snap.get("attention") or [])
    schedule, run = snap.get("schedule") or {}, snap.get("run") or {}
    active = run.get("active")

    if schedule.get("installed") and job_loaded is False:
        out.append({"id": "job-not-loaded", "level": "error",
                    "text": "The nightly job is installed but not loaded, so it won't run.",
                    "fix": "hearth schedule install"})
    if not schedule.get("installed"):
        out.append({"id": "job-off", "level": "warn", "text": "No nightly run is scheduled.",
                    "fix": "hearth schedule install"})

    quiet = active is not None or (woke_at is not None and now - woke_at < WAKE_GRACE)
    if not quiet:
        last_ok = run.get("last_success_at")
        if last_ok is None or now - last_ok > OVERDUE:
            nightly = run.get("last_nightly") or {}
            why = nightly.get("reason") or nightly.get("status")
            since = "yet" if last_ok is None else f"for {_ago(now - last_ok)}"
            out.append({"id": "overdue", "level": "warn",
                        "text": f"No successful run {since}"
                                + (f" (last nightly attempt: {why})" if why else "") + ".",
                        "fix": "hearth run"})
        base = run.get("nightly_base_at")
        if schedule.get("installed") and job_loaded is not False and (
                base is None or now - base > NIGHTLY_MISSING):
            out.append({"id": "nightly-missing", "level": "warn",
                        "text": "The nightly job hasn't started in over 2 days.",
                        "fix": f"Look at {scheduler.log_path()}, then `hearth run`."})
        # Only against a nightly attempt recorded by this version: before it, runs were
        # recorded before the knowledge-base and cards steps, and skips weren't recorded.
        finished = (run.get("last_nightly") or {}).get("finished_at")
        if log_mtime is not None and finished is not None and log_mtime > finished + CRASH_GRACE:
            out.append({"id": "nightly-crashed", "level": "warn",
                        "text": "The nightly job started but stopped before recording a run.",
                        "fix": f"Look at {scheduler.log_path()}."})
    if run.get("interrupted"):
        at = run.get("interrupted_at")
        when = ""
        if isinstance(at, (int, float)):
            try:
                when = " (started " + time.strftime("%a %d %b %H:%M", time.localtime(at)) + ")"
            except (OverflowError, OSError, ValueError):
                when = ""
        out.append({"id": "interrupted", "level": "warn",
                    "text": f"A run was interrupted before it finished{when}.",
                    "fix": "hearth run"})
    stuck = sorted(c["id"] for c in snap.get("claimed") or []
                   if isinstance(c, dict) and type(c.get("id")) is int
                   and type(c.get("claimed_at")) in (int, float)
                   and now - c["claimed_at"] > STUCK_AFTER)
    if len(stuck) == 1:
        out.append({"id": "card-stuck", "level": "warn",
                    "text": f"Card {stuck[0]} started running over 10 minutes ago and never "
                            "finished.",
                    "fix": "Check Reminders, Calendar or Mail for it, then "
                           f"`hearth cards dismiss {stuck[0]}`."})
    elif stuck:
        out.append({"id": "card-stuck", "level": "warn",
                    "text": f"Cards {', '.join(map(str, stuck))} started running over 10 "
                            "minutes ago and never finished.",
                    "fix": "Check Reminders, Calendar or Mail for them, then dismiss each with "
                           "`hearth cards dismiss <id>`."})
    return sorted(out, key=lambda w: LEVELS.get(w.get("level"), 3))


# --- publishing ----------------------------------------------------------------------------

def write(snap: dict) -> Path:
    """Replace status.json with `snap` (see publish, which is what Hearth itself uses)."""
    return _locked(lambda: snap)[1]


def publish(cfg: config.Config, store: Store, wait: float | None = None) -> dict:
    """Take a snapshot and publish it, both while holding status.lock: of two writers, the one
    that looked last writes last, so an older view never lands over a newer one. `wait`:
    give up (TimeoutError) if the lock isn't free within that many seconds."""
    return _locked(lambda: snapshot(cfg, store), wait)[0]


def _locked(make, wait: float | None = None) -> tuple[dict, Path]:
    """Replace status.json atomically (mode 0600, in a 0700 folder), one writer at a time."""
    folder = status_dir()
    config.ensure_private_dir(config.data_dir())
    config.ensure_private_dir(folder)
    lock = os.open(folder / "status.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                   config.FILE_MODE)
    try:
        if wait is None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("status.lock is busy") from None
                    time.sleep(0.02)
        snap = make()
        fd, tmp = tempfile.mkstemp(prefix=".status.", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(snap, f, indent=1, sort_keys=True)
                f.write("\n")
            os.chmod(tmp, config.FILE_MODE)
            os.replace(tmp, status_path())     # a symlink planted there is replaced, not followed
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
    return snap, status_path()


def refresh(cfg: config.Config | None = None, store: Store | None = None,
            wait: float | None = None) -> None:
    """Best effort: publish a fresh snapshot, trying once more after a moment if that fails
    (a busy database, say): the menu bar reads a run that vanished without a last word as
    interrupted. Never raises an error; a failure is one line on stderr, because a run must
    not fail over its status display. `wait`: see publish."""
    for attempt in (1, 2):
        try:
            cfg = cfg or config.load()
            if store is not None:
                publish(cfg, store, wait)
            else:
                with Store() as own:
                    publish(cfg, own, wait)
            return
        except Exception as e:  # noqa: BLE001 - see the docstring
            if attempt == 2 or isinstance(e, TimeoutError):
                print(f"(status not updated: {type(e).__name__})", file=sys.stderr)
                return
            time.sleep(0.2)
