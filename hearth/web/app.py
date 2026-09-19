"""The local dashboard: review cards, read notes, see every log.

It binds to 127.0.0.1 only and is protected by a token minted at startup: without it, any web
page you happen to be visiting could talk to the dashboard through your browser. The token
arrives once in the URL, is stored in a strict same-site cookie, and every API call must also
send it as a header, so a cross-site request cannot use the cookie on its own.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .. import actions, cards, config, mcp_server, pipeline, runlock, sources
from ..llm import OllamaClient
from ..store import Store

STATIC = Path(__file__).parent / "static"
COOKIE = "hearth_token"
TOKEN_HEADER = "x-hearth-token"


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
               model_factory=None) -> FastAPI:
    cfg = cfg or config.load()
    token = token or secrets.token_urlsafe(24)
    model_factory = model_factory or (lambda: OllamaClient(cfg.local))
    state = RunState()
    lock = threading.Lock()

    app = FastAPI(title="Hearth", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.token = token

    def store() -> Store:
        # One connection per request; the store is thread-safe but short-lived is simpler.
        with Store() as s:
            yield s

    def require_token(request: Request, x_hearth_token: str = Header(default="")) -> None:
        supplied = x_hearth_token or request.cookies.get(COOKIE, "")
        if not secrets.compare_digest(supplied, token):
            raise HTTPException(status_code=401, detail="bad or missing token")

    api = Depends(require_token)

    @app.get("/")
    def index(response: Response, t: str = Query(default="")):
        if secrets.compare_digest(t, token):
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=86400)
            return response
        return FileResponse(STATIC / "index.html")

    @app.get("/api/state")
    def api_state(_=api, s: Store = Depends(store)):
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
        }

    @app.get("/api/cards")
    def api_cards(status: str = "pending", _=api, s: Store = Depends(store)):
        runner = actions.Runner.from_config(cfg)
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
        runner = actions.Runner.from_config(cfg, dry_run=dry_run)
        if not dry_run and not expect:
            # Only what the user was shown may run: the page sends the card's confirm digest.
            return JSONResponse({"ok": False, "error": "missing confirmation (expect)"},
                                status_code=400)
        try:
            return {"ok": True, "result": cards.fire(s, card_id, runner, expect=expect or None,
                                                     at=at)}
        except cards.Changed as e:
            return JSONResponse({"ok": False, "error": str(e), "changed": True},
                                status_code=409)
        except (actions.ActionError, cards.NotFireable) as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    @app.post("/api/cards/{card_id}/dismiss")
    def api_dismiss(card_id: int, _=api, s: Store = Depends(store)):
        try:
            cards.dismiss(s, card_id)
        except cards.NotFireable as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=404)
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
            params = cards.edit(s, card_id, {k: str(v) for k, v in body.items()},
                                expect=expect, runner=actions.Runner.from_config(cfg))
        except cards.Changed as e:
            return JSONResponse({"ok": False, "error": str(e), "changed": True},
                                status_code=409)
        except (actions.ActionError, cards.NotFireable) as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        written = {**s.get_card(card_id), "params": params}      # what this edit wrote
        return {"ok": True, "params": params,
                "confirm": cards.confirm_digest(written, actions.Runner.from_config(cfg))}

    @app.get("/api/notes")
    def api_notes(_=api):
        vault = mcp_server.Vault(cfg.kb_dir)
        return [{"path": n.path, "title": n.title, "chars": n.chars} for n in vault.notes()]

    @app.get("/api/note")
    def api_note(path: str, _=api):
        text = mcp_server.Vault(cfg.kb_dir).read(path)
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
    def api_run(steps: str = "ingest,kb,cards", _=api):
        wanted = [s.strip() for s in steps.split(",") if s.strip()]
        busy = runlock.holder()
        if busy is not None or not lock.acquire(blocking=False):
            return JSONResponse({"ok": False, "error": runlock.describe(busy) if busy
                                 else "a run is already in progress"}, status_code=409)
        state.running, state.error, state.lines, state.step = True, "", [], "starting"
        state.summary = ""
        threading.Thread(target=_run, args=(wanted,), daemon=True).start()
        return {"ok": True}

    def _run(wanted: list[str]) -> None:
        summary: list[str] = []
        try:
            model = model_factory()
            with Store() as s:
                outcome = pipeline.full_run(
                    cfg, s, model, origin="dashboard", steps=wanted,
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
            state.summary = " ".join(summary)
            state.running = False
            state.step = ""
            state.finished_at = time.time()
            lock.release()

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def serve(cfg: config.Config | None = None, host: str = "127.0.0.1", port: int = 8765,
          open_browser: bool = False) -> str:
    """Run the dashboard. Returns the URL it was reachable at (after it stops)."""
    import subprocess

    import uvicorn

    cfg = cfg or config.load()
    token = secrets.token_urlsafe(24)
    app = create_app(cfg, token)
    url = f"http://{host}:{port}/?t={token}"
    print(f"Dashboard: {url}\n(Only this Mac can reach it. Ctrl-C to stop.)", flush=True)
    if open_browser:
        subprocess.run(["/usr/bin/open", url], check=False)
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return url
