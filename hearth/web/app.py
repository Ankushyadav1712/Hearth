"""The local dashboard: review cards, read notes, see every log.

It binds to 127.0.0.1 only and is protected by a token minted at startup: without it, any web
page you happen to be visiting could talk to the dashboard through your browser. The token
arrives once in the URL and is then kept in a strict same-site, http-only cookie (one per port,
so two dashboards never overwrite each other's); the page's own requests carry that cookie, and
programs such as the menu-bar app send the token as a header instead. A cross-site page has
neither.

`hearth serve --background` is the menu bar's helper: the same app on a random local port, its
address and token in ~/.hearth/menubar/dashboard.json (readable by you only, removed when it
stops), no browser, and it exits after a while of nothing to do. launchd starts it for the
menu bar, as the Python that already has your permissions: the menu-bar app itself has none.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .. import (__version__, actions, cards, config, mcp_server, pipeline, runlock, scheduler,
               sources, status)
from ..llm import OllamaClient
from ..store import Store

STATIC = Path(__file__).parent / "static"
COOKIE = "hearth_token"
TOKEN_HEADER = "x-hearth-token"
ORIGINS = ("dashboard", "menubar")
RELOAD_REFUSED = ("macOS wouldn't switch the nightly run back on. It may be switched off in "
                  "System Settings → General → Login Items & Extensions; or run "
                  "`hearth schedule install`.")


class Settings:
    """The config as it is now. A dashboard or helper can run for a while, so config.toml is
    read again whenever it changes: switching the cloud off, or moving the notes folder, takes
    effect at the next request, as it does for the CLI and the nightly job. A config that can't
    be read keeps the last good one. Tests pass a fixed config."""

    def __init__(self, fixed: config.Config | None = None):
        self.fixed = fixed
        self._cfg: config.Config | None = None
        self._stamp = None
        self._lock = threading.Lock()
        self.error: str | None = None      # config.toml as it is now doesn't parse

    def __call__(self) -> config.Config:
        if self.fixed is not None:
            return self.fixed
        try:
            st = config.config_path().stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            stamp = None
        with self._lock:
            if self._cfg is None or stamp != self._stamp:
                try:
                    self._cfg, self._stamp, self.error = config.load(), stamp, None
                except config.ConfigError as e:
                    if self._cfg is None:
                        raise
                    self._stamp, self.error = stamp, str(e)
            return self._cfg

    def strict(self) -> config.Config:
        """For anything that acts: the config, or ConfigError while config.toml doesn't
        parse. The CLI and the nightly job stop on a broken config too; acting on the last
        good one could, say, keep the cloud on after you switched it off."""
        cfg = self()
        if self.error is not None:
            raise config.ConfigError(self.error)
        return cfg


class Activity:
    """When the app was last used and whether it is busy: the background helper exits after a
    while of nothing, never in the middle of a request (a card being run) or a run."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self.in_flight = 0
        self.last = clock()

    def begin(self, touch: bool = True) -> None:
        with self._lock:
            self.in_flight += 1
            if touch:
                self.last = self.clock()

    def end(self, touch: bool = True) -> None:
        with self._lock:
            self.in_flight -= 1
            if touch:
                self.last = self.clock()

    def touch(self) -> None:
        with self._lock:
            self.last = self.clock()

    def idle_for(self, running: bool) -> float:
        with self._lock:
            return 0.0 if self.in_flight or running else self.clock() - self.last


@dataclass
class RunState:
    """Progress of a manual run started from the dashboard."""

    running: bool = False
    step: str = ""
    lines: list[str] = field(default_factory=list)
    finished_at: float = 0.0
    error: str = ""
    summary: str = ""          # one line shown after a run: what happened, in plain words

    def note(self, line: str) -> None:
        self.lines.append(line)
        del self.lines[:-200]


def create_app(cfg: config.Config | None = None, token: str | None = None,
               model_factory=None, *, cookie: str = COOKIE, events=None,
               activity: Activity | None = None, hosts: frozenset[str] | None = None,
               interactive: bool = False) -> FastAPI:
    """`cfg`: a fixed config (tests); by default config.toml is followed as it changes.
    `events(operation, card_id, result)` hears what was done, for a log: codes and ids only,
    never card text. `hosts`: the Host headers accepted (the helper: only its own address).
    `interactive`: started by hand from a terminal (so a permission belongs to that terminal),
    rather than by launchd as the menu bar's helper."""
    settings = Settings(cfg)
    settings()                                    # a broken config fails now, not mid-request
    token = token or secrets.token_urlsafe(24)
    model_factory = model_factory or (lambda: OllamaClient(settings().local))
    state = RunState()
    lock = threading.Lock()
    def event(operation: str, card_id: int | None, result: str) -> None:
        # A log line never changes what happened: a log that can't be written is skipped.
        try:
            if events is not None:
                events(operation, card_id, result)
        except Exception:  # noqa: BLE001 - see above
            pass

    app = FastAPI(title="Hearth", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.token = token
    app.state.run_state = state
    app.state.activity = activity = activity or Activity()

    @app.middleware("http")
    async def own_host(request: Request, call_next):
        # Only the address the helper was started on (DNS rebinding gets a foreign Host).
        if hosts is not None and request.headers.get("host", "") not in hosts:
            return _no_frame(JSONResponse({"ok": False, "error": "wrong host"},
                                          status_code=421))
        # Never inside another page's frame: a page on another local port could otherwise lay
        # the signed-in dashboard under a decoy and have your click land on Run or Dismiss.
        return _no_frame(await call_next(request))

    def store() -> Store:
        # One connection per request; the store is thread-safe but short-lived is simpler.
        with Store() as s:
            yield s

    def require_token(request: Request, x_hearth_token: str = Header(default="")):
        supplied = x_hearth_token or request.cookies.get(cookie, "")
        if not secrets.compare_digest(supplied, token):
            raise HTTPException(status_code=401, detail="bad or missing token")
        if not x_hearth_token and request.method not in ("GET", "HEAD"):
            # The cookie alone signs in the dashboard's own page, not a page on another local
            # port (cookies and SameSite ignore ports): a change must come from this origin.
            own = f"{request.url.scheme}://{request.headers.get('host', '')}"
            if (request.headers.get("origin") != own
                    and request.headers.get("sec-fetch-site") != "same-origin"):
                raise HTTPException(status_code=403, detail="not from the dashboard's own page")
        # Only what you do counts as use: the open dashboard's status poll doesn't keep the
        # helper alive, and a request without the token never does.
        poll = (request.method == "GET" and request.url.path == "/api/state"
                and request.query_params.get("active") != "1")   # the page says you're there
        activity.begin(touch=not poll)
        try:
            yield
        finally:
            activity.end(touch=not poll)

    api = Depends(require_token)

    @app.get("/")
    def index(response: Response, t: str = Query(default="")):
        if secrets.compare_digest(t, token):
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(cookie, token, httponly=True, samesite="strict", max_age=86400)
            return response
        return FileResponse(STATIC / "index.html")

    @app.get("/api/ping")
    def api_ping(_=api):
        return {"ok": True, "version": __version__, "pid": os.getpid()}

    @app.get("/api/state")
    def api_state(_=api, s: Store = Depends(store)):
        cfg = settings()                      # the last good one, for display
        counts = s.verdict_counts()
        notes = [n for n in s.kb_notes()]
        return {
            "items": {"keep": counts.get("keep", 0), "junk": counts.get("junk", 0),
                      "sensitive": counts.get("sensitive", 0),
                      "pending_kb": len(s.kept_items(pending_kb=True))},
            "cards": len(s.list_cards("pending")),
            "notes": len(notes),
            "kb_path": str(cfg.kb_dir),
            "model": cfg.local.model,
            "cloud": {"enabled": cfg.cloud.enabled, "tasks": cfg.cloud.tasks,
                      "provider": cfg.cloud.provider,
                      "requests": len(s.recent("egress", 1000))},
            "sources": {name: {"enabled": cfg.source(name).enabled, "status": src.status()}
                        for name, src in sources.build(cfg, include_disabled=True).items()},
            "run": {"running": state.running, "step": state.step, "lines": state.lines[-40:],
                    "error": state.error, "finished_at": state.finished_at,
                    "summary": state.summary},
            "config_error": settings.error,       # config.toml doesn't parse: nothing can run
        }

    @app.get("/api/cards")
    def api_cards(status: str = "pending", _=api, s: Store = Depends(store)):
        runner = actions.Runner.from_config(settings())
        out = []
        for card in s.list_cards(status or None):
            name = card["action_type"]
            card["title"] = actions.clean_text(card["title"] or "")
            card["why"] = actions.clean_text(card["why"] or "")
            card["confirm"] = cards.confirm_digest(card, runner)     # of what is stored
            card["preview"] = actions.preview(name, card["params"])
            card["params"] = actions.shown(name, card["params"])      # as it will run
            card["fields"] = [f.name for f in actions.get(name).fields]
            card["verb"] = actions.verb(name)
            card["consequence"] = actions.consequence(name, card["params"], runner)
            card["link_host"] = (actions.link_host(card["params"].get("url", ""))
                                 if name == "open_url" else None)
            out.append(card)
        return out

    @app.post("/api/cards/{card_id}/fire")
    def api_fire(card_id: int, dry_run: bool = False, expect: str = "", at: float | None = None,
                 _=api, s: Store = Depends(store)):
        try:
            runner = actions.Runner.from_config(settings.strict(), dry_run=dry_run,
                                                interactive=interactive)
        except config.ConfigError as e:
            event("dry-run" if dry_run else "fire", card_id, "config-error")
            return JSONResponse({"ok": False, "error": _config_error(e)}, status_code=503)
        if not dry_run and not expect:
            # Only what the user was shown may run: the page sends the card's confirm digest.
            return JSONResponse({"ok": False, "error": "missing confirmation (expect)"},
                                status_code=400)
        what = "dry-run" if dry_run else "fire"
        try:
            result = cards.fire(s, card_id, runner, expect=expect or None, at=at)
        except cards.Changed as e:
            event(what, card_id, "changed")
            return JSONResponse({"ok": False, "error": str(e), "changed": True},
                                status_code=409)
        except cards.NotFireable as e:
            event(what, card_id, "refused")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        except actions.Blocked as e:
            # macOS refused the permission: nothing ran and the card is still waiting.
            event(what, card_id, "blocked")
            return JSONResponse({"ok": False, "error": str(e), "blocked": True},
                                status_code=400)
        except actions.Uncertain as e:
            # The app had answered: it may have run. The card is marked failed, and says so.
            event(what, card_id, "maybe-ran")
            return JSONResponse({"ok": False, "error": f"It may have run: {e}",
                                 "maybe_ran": True}, status_code=400)
        except actions.ActionError as e:
            event(what, card_id, "failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        except Exception as e:  # noqa: BLE001 - the card is marked failed; say so, in fixed words
            # Stopped part-way: cards.fire records that it may have run, so the answer says the
            # same. (A card left waiting, e.g. the pre-action refresh failing, did not run.)
            event(what, card_id, f"error {type(e).__name__}")
            try:
                ran = str(s.get_card(card_id)["result"] or "").startswith(cards.MAYBE_RAN)
            except Exception:  # noqa: BLE001 - the card is gone: keep to the fixed words
                ran = False
            return JSONResponse(
                {"ok": False, "maybe_ran": ran,
                 "error": (f"It may have run: it stopped part-way ({type(e).__name__})" if ran
                           else f"it failed ({type(e).__name__})")}, status_code=500)
        event(what, card_id, "done")
        return {"ok": True, "result": result}

    @app.post("/api/cards/{card_id}/dismiss")
    def api_dismiss(card_id: int, _=api, s: Store = Depends(store)):
        try:
            cards.dismiss(s, card_id)
        except cards.NotFireable as e:
            event("dismiss", card_id, "refused")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=404)
        except Exception as e:  # noqa: BLE001 - fixed words, never the card's text
            event("dismiss", card_id, f"error {type(e).__name__}")
            return JSONResponse({"ok": False, "error": f"it failed ({type(e).__name__})"},
                                status_code=500)
        event("dismiss", card_id, "done")
        return {"ok": True}

    @app.patch("/api/cards/{card_id}")
    async def api_edit(card_id: int, request: Request, expect: str = "", _=api,
                       s: Store = Depends(store)):
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "expected an object"}, status_code=400)
        if not expect:
            # An edit lands only on the card the page was showing, never on a newer one.
            return JSONResponse({"ok": False, "error": "missing confirmation (expect)"},
                                status_code=400)
        try:
            runner = actions.Runner.from_config(settings.strict(), interactive=interactive)
        except config.ConfigError as e:
            return JSONResponse({"ok": False, "error": _config_error(e)}, status_code=503)
        try:
            params = cards.edit(s, card_id, {k: str(v) for k, v in body.items()},
                                expect=expect, runner=runner)
        except cards.Changed as e:
            return JSONResponse({"ok": False, "error": str(e), "changed": True},
                                status_code=409)
        except (actions.ActionError, cards.NotFireable) as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        written = {**s.get_card(card_id), "params": params}      # what this edit wrote
        return {"ok": True, "params": params,
                "confirm": cards.confirm_digest(written, actions.Runner.from_config(settings()))}

    @app.get("/api/notes")
    def api_notes(_=api):
        vault = mcp_server.Vault(settings().kb_dir)
        return [{"path": n.path, "title": n.title, "chars": n.chars} for n in vault.notes()]

    @app.get("/api/note")
    def api_note(path: str, _=api):
        text = mcp_server.Vault(settings().kb_dir).read(path)
        if text is None:
            raise HTTPException(status_code=404, detail="no such note")
        return {"path": path, "text": text}

    @app.get("/api/items")
    def api_items(limit: int = 50, _=api, s: Store = Depends(store)):
        return s.kept_items()[-limit:][::-1]

    @app.get("/api/logs/{kind}")
    def api_logs(kind: str, limit: int = 100, _=api, s: Store = Depends(store)):
        if kind not in ("audit", "egress", "mcp_access", "runs"):
            raise HTTPException(status_code=404, detail="unknown log")
        rows = s.recent(kind, limit)
        if kind == "runs":
            for row in rows:
                try:
                    counters = json.loads(row["counters"])
                except ValueError:
                    counters = {}
                problems = counters.pop("problems", {}) if isinstance(counters, dict) else {}
                notes = counters.pop("notes", {}) if isinstance(counters, dict) else {}
                row["problems"] = "; ".join(
                    [f"{k}: {v}" for k, v in problems.items()]
                    + [f"{k}: {n}" for k, ns in notes.items() for n in ns])
                row["counters"] = json.dumps(counters)
        return rows

    @app.post("/api/run")
    def api_run(steps: str = "ingest,kb,cards", origin: str = "dashboard", _=api):
        wanted = [s.strip() for s in steps.split(",") if s.strip()]
        if origin not in ORIGINS or not set(wanted) <= set(pipeline.FULL_STEPS):
            return JSONResponse({"ok": False, "error": "unknown origin or step"},
                                status_code=400)
        try:
            settings.strict()
        except config.ConfigError as e:
            event("run", None, "config-error")
            return JSONResponse({"ok": False, "error": _config_error(e)}, status_code=503)
        busy = runlock.holder()
        if busy is not None or not lock.acquire(blocking=False):
            event("run", None, "busy")
            return JSONResponse({"ok": False, "error": runlock.describe(busy) if busy
                                 else "a run is already in progress"}, status_code=409)
        state.running, state.error, state.lines, state.step = True, "", [], "starting"
        state.summary = ""
        event("run", None, "started")
        threading.Thread(target=_run, args=(wanted, origin), daemon=True).start()
        return {"ok": True}

    @app.post("/api/schedule/reload")
    def api_reload(_=api):
        """Switch the nightly job back on from its existing plist (never rewritten)."""
        try:
            outcome = scheduler.reload()
        except Exception:  # noqa: BLE001 - launchd said no, or couldn't be asked
            event("reload", None, "refused")
            return JSONResponse({"ok": False, "error": RELOAD_REFUSED}, status_code=502)
        event("reload", None, outcome)
        if outcome == "missing":
            return JSONResponse({"ok": False, "error": "There is no nightly job to switch "
                                 "on: run `hearth schedule install`."}, status_code=404)
        status.refresh(settings())
        return {"ok": True, "result": outcome}

    def _run(wanted: list[str], origin: str = "dashboard") -> None:
        summary: list[str] = []
        try:
            cfg = settings.strict()                # one config for the whole run
            model = model_factory()
            with Store() as s:
                outcome = pipeline.full_run(
                    cfg, s, model, origin=origin, steps=wanted,
                    precheck=getattr(model, "problem", None),
                    step=lambda name: setattr(state, "step", name),
                    ingest_progress=lambda msg, item, out: state.note(
                        msg if item is None else
                        (f"kept: {out.title}" if out.verdict == "keep" else f"({out.verdict})")),
                    kb_progress=state.note, wait=0)
            if outcome.ingest is not None:
                summary = pipeline.summarize(outcome.ingest, cfg)
                for line in summary:
                    state.note(line)
            if outcome.notes_written is not None:
                state.note(f"{outcome.notes_written} note(s) written")
            if outcome.nothing_new:
                # Asking again about unchanged items only produces duplicates.
                summary.append("No new cards (nothing new to look at).")
                state.note(summary[-1])
            elif outcome.cards_new is not None:
                summary.append(f"{outcome.cards_new} new card(s)." if outcome.cards_new
                               else "No new cards this time.")
                for reason in outcome.dropped:
                    state.note(f"dropped: {reason}")
                state.note(summary[-1])
            if outcome.error:
                state.error = outcome.error
                state.note(f"stopped: {outcome.error}")
        except Exception as e:  # pragma: no cover - unexpected, still shown in the UI
            state.error = f"{type(e).__name__}: {e}"
            state.note(state.error)
        finally:
            activity.touch()                  # the result is news: give the page time to show it
            state.summary = " ".join(summary)
            state.running = False
            state.step = ""
            state.finished_at = time.time()
            lock.release()
            event("run", None, "finished")

    @app.exception_handler(Exception)
    async def failed(request: Request, exc: Exception):
        # Anything else that goes wrong: its type, never its text (which may hold card content).
        event("error", None, type(exc).__name__)
        return _no_frame(JSONResponse({"ok": False, "error": f"it failed ({type(exc).__name__})"},
                                      status_code=500))

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def serve(cfg: config.Config | None = None, host: str = "127.0.0.1", port: int = 8765,
          open_browser: bool = False) -> str:
    """Run the dashboard. Returns the URL it was reachable at (after it stops)."""
    import subprocess

    import uvicorn

    token = secrets.token_urlsafe(24)
    app = create_app(None, token, cookie=f"{COOKIE}_{port}", interactive=True,
                     hosts=frozenset({f"127.0.0.1:{port}", f"localhost:{port}"}))
    url = f"http://{host}:{port}/?t={token}"
    print(f"Dashboard: {url}\n(Only this Mac can reach it. Ctrl-C to stop.)", flush=True)
    if open_browser:
        subprocess.run(["/usr/bin/open", url], check=False)
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)
    return url


def _no_frame(response):
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return response


def _config_error(e: Exception) -> str:
    return (f"config.toml has an error, so nothing was run: {e}. Fix it (`hearth doctor` "
            "shows it too), then try again.")


# --- the menu bar's helper -------------------------------------------------------------------

HELPER_SCHEMA = 1


def helper_path() -> Path:
    return status.status_dir() / "dashboard.json"


def _write_helper(info: dict) -> None:
    folder = status.status_dir()
    config.ensure_private_dir(config.data_dir())
    config.ensure_private_dir(folder)
    fd, tmp = tempfile.mkstemp(prefix=".dashboard.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(info, f)
        os.chmod(tmp, config.FILE_MODE)
        os.replace(tmp, helper_path())
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _remove_helper(pid: int) -> None:
    """Remove dashboard.json if it is still this helper's (a newer one may have replaced it)."""
    path = helper_path()
    try:
        if json.loads(path.read_text()).get("pid") == pid:
            path.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def _log_event(operation: str, card_id: int | None, result: str) -> None:
    """One line in dashboard.log (launchd sends stdout there): what, which card, the outcome.
    Never card text."""
    card = f" card={card_id}" if card_id is not None else ""
    try:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {operation}{card} {result}", flush=True)
    except (OSError, ValueError):
        pass                                   # the log went away (a closed terminal)


def _detach(signum, frame) -> None:
    """The terminal went away: send what would have gone to it nowhere, and carry on."""
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.dup2(null, 2)
        os.close(null)
    except OSError:
        pass


def serve_background(cfg: config.Config | None = None, idle_minutes: float = 10.0) -> None:
    """The menu bar's helper: serve on a random 127.0.0.1 port until nothing has happened for
    `idle_minutes` (never during a request or a run), then stop and remove dashboard.json."""
    import uvicorn

    import signal

    token = secrets.token_urlsafe(24)              # 32 characters of A-Z a-z 0-9 - _
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        port = sock.getsockname()[1]
        # cfg=None: config.toml is followed as it changes (the helper lives for a while).
        app = create_app(None, token, cookie=f"{COOKIE}_{port}", events=_log_event,
                         hosts=frozenset({f"127.0.0.1:{port}"}))
        # "critical": uvicorn prints no tracebacks (their text can hold card content); the
        # event lines are the log.
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False,
                                               lifespan="off"))
        pid = os.getpid()
        stop = threading.Event()
        why = ["ended"]
        idle = max(0.0, idle_minutes) * 60
        activity, run_state = app.state.activity, app.state.run_state

        def watch() -> None:
            while not stop.wait(min(5.0, max(0.05, idle / 4))):
                if activity.idle_for(run_state.running) >= idle:
                    why[0] = "idle"
                    server.should_exit = True
                    return

        def stopped(signum, frame) -> None:
            # uvicorn shuts down on these first, then raises them again with these handlers
            # back in place: so the cleanup below runs instead of the process just dying
            # (launchctl bootout and logging out send SIGTERM).
            why[0] = signal.Signals(signum).name
            raise SystemExit(0)
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, stopped)       # before dashboard.json exists: no gap
            # launchd never sends SIGHUP; a closed terminal would, and uvicorn doesn't wait for
            # a card being run on that one. So keep going, writing from now on to nowhere
            # (the terminal is gone), and stop by itself when idle.
            signal.signal(signal.SIGHUP, _detach)
        try:
            _write_helper({"schema": HELPER_SCHEMA, "pid": pid, "port": port, "token": token,
                           "started_at": time.time(), "version": __version__})
            _log_event("start", None, f"port={port}")
            status.refresh(cfg)
            threading.Thread(target=watch, daemon=True).start()
            server.run(sockets=[sock])
        finally:
            stop.set()
            _remove_helper(pid)
            _log_event("stop", None, why[0])
    finally:
        sock.close()
        sys.stdout.flush()
