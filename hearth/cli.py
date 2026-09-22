"""Command-line entry point: `hearth <command>`."""

from __future__ import annotations

import argparse
import json
import sys
import time

from . import __version__, config, doctor, pii
from .store import Store

SYMBOLS = {doctor.OK: "✓", doctor.WARN: "!", doctor.FAIL: "✗"}


def cmd_init(args: argparse.Namespace) -> int:
    path, created = config.write_default(overwrite=args.force)
    print(("Created " if created else "Kept existing ") + str(path))
    with Store() as store:
        print(f"State database ready at {store.path}")
    print("\nNext: run `hearth doctor` to check your setup.")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = doctor.run_all()
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f" {SYMBOLS[c.status]} {c.name.ljust(width)}  {c.detail}")
        if c.fix and c.status != doctor.OK:
            print(f"   {' ' * width}  → {c.fix}")
    failed = sum(c.status == doctor.FAIL for c in checks)
    warned = sum(c.status == doctor.WARN for c in checks)
    print(f"\n{failed} problem(s), {warned} warning(s).")
    return 1 if failed else 0


def cmd_egress(args: argparse.Namespace) -> int:
    cfg = config.load()
    state = "ON for " + ", ".join(cfg.cloud.tasks) if cfg.cloud.enabled else "OFF"
    print(f"Cloud: {state} ({cfg.cloud.provider}, {cfg.cloud.model})\n")
    with Store() as store:
        rows = store.recent("egress", args.limit)
    if not rows:
        print("Nothing has been sent to the cloud.")
        return 0
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"]))
        print(f"{when}  {r['provider']:<18} task={r['task']:<6} {r['bytes']:>7} bytes  "
              f"sha256={r['sha256'][:12]}")
        if args.verbose:
            print(f"    {r['redacted_preview']!r}")
    return 0


def cmd_redact(args: argparse.Namespace) -> int:
    text = sys.stdin.read()
    redactor = pii.Redactor(config.load().privacy.deny_terms)
    try:
        safe = redactor.redact(text)
    except pii.DeniedContent:
        print("[dropped: mentions one of your deny_terms]", file=sys.stderr)
        return 3
    sys.stdout.write(safe.text)
    if safe.kinds:
        print(f"\n[redacted: {', '.join(sorted(safe.kinds))}]", file=sys.stderr)
    return 0


def cmd_sources(args: argparse.Namespace) -> int:
    from . import sources

    cfg = config.load()
    if args.action == "status":
        for name, src in sources.build(cfg, include_disabled=True).items():
            enabled = cfg.source(name).enabled
            state = src.status()
            extra = ""
            if name in ("imessage", "whatsapp") and enabled:
                source = cfg.source(name)
                n = len(source.include_chats)
                extra = ({"listed": f"  ({n} chat{'s' if n != 1 else ''} opted in)",
                          "all": "  (every conversation bar one-way senders)",
                          "everything": "  (every chat)"}[source.chats])
                if source.chats != "listed" and source.exclude_chats:
                    extra = extra[:-1] + f", {len(source.exclude_chats)} excluded)"
            print(f" {'on ' if enabled else 'off'}  {name:<9} {state}{extra}")
        print("\nEnable sources in ~/.hearth/config.toml. A chat source reads the chats you list "
              'in include_chats, or every conversation with chats = "all" '
              "(see `hearth sources chats imessage`).")
        return 0

    name = args.name
    if name not in sources.REGISTRY:
        print(f"Unknown source {name!r}. Choose from: {', '.join(sources.REGISTRY)}",
              file=sys.stderr)
        return 2
    src = sources.get(cfg, name)
    try:
        if args.action == "chats":
            if not hasattr(src, "list_chats"):
                print(f"{name} has no chats.", file=sys.stderr)
                return 2
            rows = src.list_chats()
            mode = cfg.source(name).chats
            reads = {"listed": f"Reading the ones you listed (✓). Add a name or number to "
                               f"[sources.{name}] include_chats to opt in.",
                     "all": f"Reading every conversation (✓) but the one-way ones — a number "
                            f"you have never answered that isn't in Contacts — and anything in "
                            f"[sources.{name}] exclude_chats.",
                     "everything": f"Reading every chat (✓) except [sources.{name}] "
                                   f"exclude_chats."}
            print(f"Chats in {name} (messages in the last {cfg.source(name).days} days). "
                  f"{reads[mode]}\n")
            for chat, count, included in rows[: args.limit]:
                mark = "✓" if included else " "
                kind = "group" if chat.is_group else "1:1  "
                print(f" {mark} {count:>6}  {kind}  {chat.name}")
            return 0

        batch = src.read(None)
        redactor = pii.Redactor(cfg.privacy.deny_terms)
        print(f"{len(batch.items)} item(s) would be read from {name}. "
              f"Showing {min(args.limit, len(batch.items))}, redacted:\n")
        for item in batch.items[: args.limit]:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(item.ts))
            try:
                title = redactor.redact(item.title).text
                body = redactor.redact(item.text[:300]).text
            except pii.DeniedContent:
                title, body = "[hidden: matches a deny-term]", ""
            print(f"── {title}  ({item.kind}, {len(item.text)} chars, {when})")
            if body:
                print("   " + body.replace("\n", "\n   "))
            print()
        return 0
    except sources.SourceUnavailable as e:
        print(f"{name}: {e}", file=sys.stderr)
        if e.status == sources.NEEDS_FDA:
            print(f"Grant Full Disk Access to {sources.fda_app()} in System Settings → "
                  "Privacy & Security → Full Disk Access, then restart it.", file=sys.stderr)
        return 1


def cmd_ingest(args: argparse.Namespace) -> int:
    from . import pipeline
    from .llm import OllamaClient

    cfg = config.load()
    model = OllamaClient(cfg.local)
    marks = {"keep": "+", "junk": "·", "sensitive": "×"}

    def progress(name, item, outcome):
        if item is None:
            print(name, flush=True)
        elif outcome.verdict == "keep":
            print(f"  + {outcome.title}", flush=True)
        else:
            # Never print titles of dropped items: they may be the sensitive part.
            print(f"  {marks[outcome.verdict]} ({outcome.verdict})", flush=True)

    from . import runlock, status

    print(f"Triaging locally with {cfg.local.model}. The first item can take a couple of "
          "minutes while the model loads.\n")
    with Store() as store:
        try:
            with runlock.hold("ingest") as held:
                held.step("reading and triaging")
                store.mark_interrupted()
                result = pipeline.ingest(cfg, store, model, only=args.source or None,
                                         limit=args.limit, progress=progress)
        except runlock.RunBusy as busy:
            print(f"Not now: {busy}. Try again when it's done.", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\nStopped. Progress so far is saved.")
            return 130
        finally:
            status.refresh(cfg, store)
    c = result.counters
    print(f"\nKept {c['keep']}, junk {c['junk']}, sensitive {c['sensitive']}, "
          f"unchanged {c['unchanged']}.")
    if result.stopped_early:
        print(f"Stopped at --limit {args.limit}; run again to continue.")
    for name, notes in result.notes.items():
        for note in notes:
            print(f"{name}: {note}")
    for name, err in result.errors.items():
        print(f"{name}: {err}", file=sys.stderr)
    return 1 if result.errors else 0


def cmd_items(args: argparse.Namespace) -> int:
    with Store() as store:
        counts = store.verdict_counts()
        items = store.kept_items()
    if args.source:
        items = [i for i in items if i["source"] == args.source]
    print(f"{counts.get('keep', 0)} kept · {counts.get('junk', 0)} junk · "
          f"{counts.get('sensitive', 0)} sensitive (no content stored)\n")
    for i in items[-args.limit:][::-1]:
        when = time.strftime("%Y-%m-%d", time.localtime(i["ts"] or i["processed_at"]))
        tags = ", ".join(i["topics"])
        print(f"{when}  [{i['source']}] {i['title']}" + (f"  #{tags}" if tags else ""))
        print(f"            {i['summary']}")
        if i["people"]:
            print(f"            people: {', '.join(i['people'])}")
    return 0


def cmd_kb(args: argparse.Namespace) -> int:
    from . import kb
    from .llm import CloudError, EgressRefused, LocalLLMError, OllamaClient

    cfg = config.load()
    with Store() as store:
        if args.action == "status":
            notes = store.kb_notes(include_deleted=True)
            live = [n for n in notes if not n["deleted"]]
            pending = len(store.kept_items(pending_kb=True))
            print(f"Folder:   {cfg.kb_dir}")
            print(f"Notes:    {sum(n['kind'] == 'topic' for n in live)} topics, "
                  f"{sum(n['kind'] == 'person' for n in live)} people")
            print(f"Deleted:  {len(notes) - len(live)} (never recreated; "
                  "`hearth kb build --restore` brings them back)")
            print(f"Pending:  {pending} kept item(s) not yet in the knowledge base")
            writer = "cloud (redacted, logged)" if cfg.cloud.enabled and "kb" in cfg.cloud.tasks \
                else f"local ({cfg.local.model})"
            print(f"Writer:   {writer}")
            return 0

        if args.action == "topics":
            from . import topics
            counts = topics.counts(store)
            singles = sum(1 for n in counts.values() if n == 1)
            print(f"{len(counts)} topic(s) for {len(store.kept_items())} kept item(s); "
                  f"{singles} have only one item.\n")
            for name, n in counts.most_common(args.limit):
                print(f"  {n:>4}  {name}")
            if singles > len(counts) / 3:
                print("\nMany one-item topics: `hearth kb regroup` proposes broader themes.")
            return 0

        if args.action == "regroup":
            return _regroup(args, cfg, store)

        if args.action == "open":
            if not cfg.kb_dir.exists():
                print("No knowledge base yet. Run `hearth kb build` first.", file=sys.stderr)
                return 1
            import subprocess
            subprocess.run(["open", str(cfg.kb_dir)], check=False)
            return 0

        try:
            result = kb.build(cfg, store, OllamaClient(cfg.local), rebuild=args.rebuild,
                              restore=args.restore, progress=lambda m: print(f"  {m}", flush=True))
        except (LocalLLMError, EgressRefused, CloudError) as e:
            print(f"Knowledge base build stopped: {e}", file=sys.stderr)
            return 1
    print(f"\n{result.items} item(s) → {len(result.written)} note(s) written, "
          f"{result.unchanged} unchanged, {result.overviews} overview(s) refreshed.")
    if result.skipped_user_owned:
        print(f"Left alone (locked or edited by you): {', '.join(result.skipped_user_owned)}")
    if result.skipped_deleted:
        print(f"Not recreated (you deleted them): {len(result.skipped_deleted)} note(s)")
    print(f"Open it with `hearth kb open` or in Obsidian: {cfg.kb_dir}")
    return 0


def _show_card(card: dict, detail: bool = False, runner=None) -> None:
    from . import actions

    print(f"[{card['id']}] {actions.clean_text(card['title'] or '')}")
    print(f"      why: {actions.clean_text(card['why'] or '')}")
    print(f"      action: {card['action_type']}")
    for line in actions.preview(card["action_type"], card["params"]):
        label, _, value = line.partition(": ")
        value = value if detail or len(value) <= 160 else value[:157] + "..."
        print(f"        {label}: {value}")
    if detail:
        print(f"      what happens: "
              f"{actions.consequence(card['action_type'], card['params'], runner)}")
    if detail and card["sources"]:
        print(f"      from: {', '.join(card['sources'])}")
    if card["result"]:
        label = "failed" if card["status"] == "failed" else "result"
        print(f"      {label}: {actions.clean_text(str(card['result']))}")


def cmd_cards(args: argparse.Namespace) -> int:
    from . import actions, cards, status
    from .llm import CloudError, EgressRefused, LocalLLMError, OllamaClient

    cfg = config.load()
    with Store() as store:
        if args.action == "make":
            print("Looking for things worth doing...", flush=True)
            try:
                result = cards.make(cfg, store, OllamaClient(cfg.local), days=args.days)
            except (LocalLLMError, EgressRefused, CloudError) as e:
                print(f"Could not prepare cards: {e}", file=sys.stderr)
                return 1
            print(f"Read {result.considered} recent item(s) via the {result.where} model. "
                  f"{len(result.created)} new card(s), {result.duplicates} already suggested.")
            for reason in result.dropped:
                print(f"  dropped: {reason}")
            if result.created:
                print()
                for card_id in result.created:
                    _show_card(store.get_card(card_id))
            return 0

        if args.action in ("show", "fire", "dismiss", "edit", "retry") and not args.id:
            print(f"Which card? Try `hearth cards` then `hearth cards {args.action} <id>`.",
                  file=sys.stderr)
            return 2

        if args.action == "list" and args.failed:
            failed = store.list_cards("failed")
            if not failed:
                print("No cards have failed.")
                return 0
            print(f"{len(failed)} card(s) failed. `hearth cards retry <id>` puts one back.\n")
            for card in failed:
                _show_card(card)
                if str(card["result"] or "").startswith(cards.MAYBE_RAN):
                    print("      check the app: this one may already have run")
                print()
            return 0

        if args.action == "list":
            pending = store.list_cards("pending")
            if not pending:
                print("No cards waiting. Run `hearth cards make` after `hearth ingest`.")
                return 0
            print(f"{len(pending)} card(s) waiting. Nothing runs until you fire it.\n")
            for card in pending:
                _show_card(card)
                print()
            print("Fire one with `hearth cards fire <id>`, change it with "
                  "`hearth cards edit <id> --set key=value`, or drop it with "
                  "`hearth cards dismiss <id>`.")
            return 0

        card = store.get_card(args.id)
        if card is None:
            print(f"No card {args.id}.", file=sys.stderr)
            return 2

        if args.action == "show":
            _show_card(card, detail=True, runner=actions.Runner.from_config(cfg))
            return 0

        if args.action == "retry":
            # A card that failed (an app wasn't running, a permission was refused...) goes back
            # to the waiting list, to be looked at and fired again.
            if card["status"] != "failed":
                print(f"Card {args.id} is {card['status']}, not failed: only a card that "
                      "failed can be put back.", file=sys.stderr)
                return 1
            if str(card["result"] or "").startswith(cards.MAYBE_RAN) and not args.yes:
                print(f"Card {args.id} may already have run: {card['result']}\n"
                      "Check the app first. If it didn't happen, put it back with "
                      f"`hearth cards retry {args.id} --yes`.", file=sys.stderr)
                return 1
            store.retry_card(args.id, time.time() + cards.EXPIRY_DAYS * 86400)
            status.refresh(cfg, store)
            fresh = store.get_card(args.id)
            if fresh["status"] != "pending":
                print(f"Card {args.id} is {fresh['status']}, not waiting.", file=sys.stderr)
                return 1
            print(f"Card {args.id} is waiting again.")
            _show_card(fresh, detail=True, runner=actions.Runner.from_config(cfg))
            return 0

        if args.action == "dismiss":
            try:
                cards.dismiss(store, args.id)
            except cards.NotFireable as e:
                print(f"Cannot dismiss card {args.id}: {e}", file=sys.stderr)
                return 1
            print(f"Dismissed card {args.id}.")
            return 0

        if args.action == "edit":
            changes = {}
            for pair in args.set or []:
                key, sep, value = pair.partition("=")
                if not sep:
                    print(f"Use --set key=value (got {pair!r}).", file=sys.stderr)
                    return 2
                changes[key.strip()] = value.strip()
            try:
                cards.edit(store, args.id, changes)
            except (actions.ActionError, cards.NotFireable) as e:
                print(f"Cannot change card {args.id}: {e}", file=sys.stderr)
                return 1
            _show_card(store.get_card(args.id), detail=True,
                       runner=actions.Runner.from_config(cfg))
            return 0

        # fire: what runs is exactly what was shown here, or nothing
        runner = actions.Runner.from_config(cfg, dry_run=args.dry_run, interactive=True)
        _show_card(card, detail=True, runner=runner)
        shown = cards.confirm_digest(card, runner)
        if not args.yes:
            try:
                answer = input("\nRun this now? [y/N] ").strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes"):
                print("Left it alone.")
                return 0
        try:
            result = cards.fire(store, args.id, runner, expect=shown)
        except cards.Changed:
            print(f"Did not run: card {args.id} changed since it was shown. Look again with "
                  f"`hearth cards show {args.id}`.", file=sys.stderr)
            return 1
        except actions.Uncertain as e:
            print(f"May have run: {e}\n"
                  "Check the app before trying again; the card is marked failed "
                  f"(`hearth cards retry {args.id} --yes` puts it back).", file=sys.stderr)
            return 1
        except (actions.ActionError, cards.NotFireable) as e:
            print(f"Did not run: {e}", file=sys.stderr)
            return 1
        print(f"Done: {result}")
        return 0


def cmd_find(args: argparse.Namespace) -> int:
    """What Hearth already knows about something. No model, nothing fetched, nothing written
    down: it reads what the nightly run filed."""
    from . import sidekick

    query = " ".join(args.words).strip()
    if not query:
        print("Say what to look for, e.g. `hearth find lease deposit`.", file=sys.stderr)
        return 2
    cfg = config.load()
    with Store() as store:
        found = sidekick.search(store, query, kb_dir=cfg.kb_dir, limit=args.limit)
    if not any(found.values()):
        print(f"Nothing about {query!r} yet. Hearth knows what it has read: "
              "`hearth sources` shows what that is.")
        return 0

    now = time.time()

    def when(ts):
        if not ts:
            return ""
        days = (now - ts) / 86400
        if days < 1:
            return time.strftime("today %H:%M", time.localtime(ts))
        if days < 7:
            return time.strftime("%a %H:%M", time.localtime(ts))
        return time.strftime("%d %b", time.localtime(ts))

    headings = {"card": "Waiting", "note": "Notes", "item": "Read"}
    for kind in ("card", "note", "item"):
        hits = found[kind]
        if not hits:
            continue
        print(f"\n{headings[kind]}")
        for hit in hits:
            tail = {"card": f"card {hit.where} · `hearth cards show {hit.where}`",
                    "note": hit.where,
                    "item": hit.where + (" · sensitive" if hit.sensitive else "")}[kind]
            print(f"  {hit.title}")
            print(f"    {tail}{'  ·  ' + when(hit.when) if when(hit.when) else ''}")
            if hit.snippet:
                print(f"    {hit.snippet}")
    return 0


def cmd_sidekick(args: argparse.Namespace) -> int:
    """The one key that opens Hearth's panel, from any app."""
    from . import hotkey, status

    path = config.config_path()
    cfg = config.load()
    if args.action is None or args.action == "show":
        if not cfg.sidekick.key:
            print("No key is set, so no panel opens and Hearth registers nothing.\n"
                  "Set one with `hearth sidekick key cmd-shift-space`.")
            return 0
        try:
            print(f"{hotkey.parse(cfg.sidekick.key)['text']}  (from {path})")
        except hotkey.BadKey as e:
            print(f"The key in {path} can't be used: {e}", file=sys.stderr)
            return 1
        return 0

    combo = " ".join(args.combo).strip()
    if args.off or combo in ("off", "none", ""):
        written, combo = "no key", ""
    else:
        try:
            written = hotkey.parse(combo)["text"]
        except hotkey.BadKey as e:
            print(f"Can't use that: {e}", file=sys.stderr)
            return 1
    try:
        text = config.read_config_text(path)
    except config.ConfigError as e:
        print(f"{e}\nRun `hearth init` first.", file=sys.stderr)
        return 1
    config.write_text_atomic(path, config.set_value(text, "sidekick", "key", combo))
    with Store() as store:
        status.refresh(config.load(), store)
    print(f"Hearth's panel opens with {written}." if combo else
          "Hearth's panel is off: no key is registered.")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    with Store() as store:
        rows = store.recent("audit", args.limit)
    if not rows:
        print("No actions have run.")
        return 0
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["ts"]))
        print(f"{when}  card {r['card_id']}  {r['action_type']}  {r['outcome']}")
        if args.verbose:
            print(f"    {r['params']}")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    import json

    from . import mcp_server

    cfg = config.load()
    if args.action == "config":
        print("Add this to your MCP client's config file, e.g. Claude Desktop's\n"
              "~/Library/Application Support/Claude/claude_desktop_config.json:\n",
              file=sys.stderr)
        print(json.dumps(mcp_server.client_config(args.client), indent=2))
        print(f"\nThe '{args.client}' client reads the notes allowed by "
              f"[mcp.clients.{args.client}] in {config.config_path()}.", file=sys.stderr)
        return 0

    if args.action == "log":
        with Store() as store:
            rows = store.recent("mcp_access", args.limit)
        if not rows:
            print("No AI app has read your knowledge base.")
            return 0
        for r in rows:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["ts"]))
            paths = ", ".join(json.loads(r["paths"])) or "-"
            print(f"{when}  {r['client']:<16} {r['tool']:<13} {paths}")
        return 0

    if args.action == "check":
        vault = mcp_server.Vault.for_client(cfg, args.client)
        notes = vault.notes()
        print(f"Client '{args.client}' may read {len(notes)} note(s) in {cfg.kb_dir}")
        print(f"  allow: {', '.join(vault.allow)}")
        print(f"  deny:  {', '.join(vault.deny) or '(nothing)'}")
        for note in notes[: args.limit]:
            print(f"    {note.path}")
        return 0

    mcp_server.serve(cfg, args.client)   # stdio: no other output allowed
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .web.app import serve, serve_background

    if args.background:
        # The menu bar's helper, started by launchd (ai.hearth.dashboard): no browser, no
        # terminal, gone after a while of nothing to do.
        serve_background(config.load(), idle_minutes=args.idle_minutes)
        return 0
    try:
        serve(config.load(), port=args.port, open_browser=not args.no_open)
    except KeyboardInterrupt:
        print("\nStopped.")
    except OSError as e:
        print(f"Could not start the dashboard on port {args.port}: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """One full pass: read new data, triage it, update the knowledge base, prepare cards."""
    from . import pipeline, scheduler, status
    from .llm import OllamaClient

    cfg = config.load()
    started = time.strftime("%Y-%m-%d %H:%M")
    say = (lambda *a: None) if args.quiet else print
    origin = args.origin or ("nightly" if args.scheduled else "manual")

    if args.scheduled and cfg.schedule.require_ac_power:
        power = scheduler.power_state()
        if not power.on_ac:
            say(f"{started}  skipped: {power.detail} (set require_ac_power = false to run anyway)")
            with Store() as store:
                # Recorded, so "the nightly job isn't starting" and "it keeps finding the Mac
                # on battery" look different.
                store.record_run(origin, "skipped", {"reason": power.detail})
                status.refresh(cfg, store)
            return 0

    model = OllamaClient(cfg.local)
    say(f"{started}  starting ({cfg.local.model})")
    sys.stdout.flush()
    steps = [name for name, skip in (("ingest", args.skip_ingest), ("kb", args.skip_kb),
                                     ("cards", args.skip_cards)) if not skip]
    def line(text: str) -> None:
        # As each step finishes (the log shows how far a run got, even if it's cut short).
        if text.startswith("stopped:"):
            print(f"  {text}", file=sys.stderr, flush=True)
        else:
            say(f"  {text}")
            sys.stdout.flush()

    with Store() as store:
        outcome = pipeline.full_run(cfg, store, model, origin=origin, steps=steps,
                                    precheck=getattr(model, "problem", None), on_line=line)
        if outcome.error and not any(outcome.error in ln for ln in outcome.lines):
            print(f"  ({outcome.error})", file=sys.stderr)      # the cause, e.g. an HTTP 401
        for reason in outcome.dropped:
            say(f"    dropped: {reason}")
        if outcome.ingest is not None:
            for name, err in outcome.ingest.errors.items():
                print(f"  {name}: {err}", file=sys.stderr)
        if outcome.exit_code or outcome.status == "skipped":
            return outcome.exit_code
        pending = len(store.list_cards("pending"))
    say(f"  done. {pending} card(s) waiting — see them with `hearth cards` or `hearth serve`.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Is Hearth running? The last runs, the nightly job and what needs attention."""
    from . import scheduler, status

    import sqlite3

    cfg = config.load()
    try:
        with Store() as store:
            snap = status.publish(cfg, store)
    except (sqlite3.Error, RuntimeError, OSError) as e:
        print(f"Hearth's database ({config.db_path()}) can't be read: {e}", file=sys.stderr)
        print("It may be from a newer Hearth, damaged, or busy with another process.",
              file=sys.stderr)
        return 1
    live = scheduler.status()
    job_loaded = live["loaded"] if live["installed"] else None
    log = scheduler.log_path()
    log_mtime = log.stat().st_mtime if log.exists() else None
    now = time.time()
    warnings = status.assess(snap, job_loaded, now, None, log_mtime)
    failing = any(w["level"] == "error" for w in warnings)
    if args.json:
        print(json.dumps({**snap, "attention": warnings, "live": {"job_loaded": job_loaded}},
                         indent=1, sort_keys=True))
        return 1 if failing else 0

    def when(ts):
        if not ts:
            return "never"
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        return time.strftime("Today %H:%M" if day == today else "%a %d %b %H:%M",
                             time.localtime(ts))

    run = snap["run"]
    origins = {"nightly": "nightly job", "manual": "hearth run", "dashboard": "dashboard",
               "menubar": "menu bar", "ingest": "hearth ingest"}
    if run["active"]:
        active = run["active"]
        print(f"Running now: {origins.get(active['origin'], 'a run')}, "
              f"since {when(active['since'])} "
              f"({active['step'] or 'working'})")
    last = run["last"]
    if last:
        print(f"Last run: {when(last['finished_at'] or last['started_at'])} · "
              + (f"{origins.get(last['origin'], last['origin'])} · " if last["origin"] else "")
              + f"{last['status']}" + (f" ({last['reason']})" if last["reason"] else ""))
        for line in last["summary"]:
            print(f"  {line}")
    else:
        print("Last run: none yet")
    print(f"Last successful run: {when(run['last_success_at'])}")
    sched = snap["schedule"]
    if sched["installed"]:
        state = {True: "loaded", False: "NOT loaded", None: "?"}[job_loaded]
        hour, minute = sched["hour"], sched["minute"]
        at = f"{hour:02d}:{minute:02d}" if type(hour) is int and type(minute) is int else "?"
        print(f"Nightly run: {at}, {state}"
              + (" (on AC power only)" if sched["require_ac_power"] else ""))
    else:
        print("Nightly run: not scheduled")
    counts = snap["counts"]
    print(f"Waiting cards: {counts['cards']} · kept items: {counts['kept']} · "
          f"notes: {counts['notes']}")
    if warnings:
        print()
        for w in warnings:
            mark = {"error": "✗", "warn": "!", "info": "·"}.get(w["level"], "!")
            print(f" {mark} {w['text']}" + (f"\n   → {w['fix']}" if w.get("fix") else ""))
    else:
        print("\nAll good.")
    return 1 if failing else 0


def cmd_schedule(args: argparse.Namespace) -> int:
    from . import scheduler, status

    cfg = config.load()
    if args.action == "install":
        try:
            path = scheduler.install(cfg)
        except RuntimeError as e:
            print(f"Could not schedule the nightly run: {e}", file=sys.stderr)
            return 1
        status.refresh(cfg)
        print(f"Scheduled every day at {cfg.schedule.hour:02d}:{cfg.schedule.minute:02d} "
              f"as your own user (no root).")
        print(f"  agent: {path}")
        print(f"  log:   {scheduler.log_path()}")
        if cfg.schedule.require_ac_power:
            print("  It skips the run when you're on battery "
                  "([schedule] require_ac_power = false to change that).")
        print("  If the Mac is asleep then, macOS runs it at the next wake. "
              "Hearth never wakes your Mac.")
        protected = [n for n in config.PROTECTED_SOURCES if cfg.source(n).enabled]
        if protected:
            from pathlib import Path
            print(f"\n  Important: the nightly job runs as the Python app, not your terminal. For "
                  f"{', '.join(protected)} it needs Full Disk Access too: System Settings → "
                  f"Privacy & Security → Full Disk Access → + → {Path(sys.executable).resolve()}")
        return 0

    if args.action == "uninstall":
        removed = scheduler.uninstall()
        status.refresh(cfg)
        print("Nightly run removed." if removed else "Nothing was scheduled.")
        return 0

    state = scheduler.status()
    if not state["installed"]:
        print("The nightly run is not scheduled. Add it with `hearth schedule install`.")
        return 0
    hour, minute = state["hour"], state["minute"]
    at = (f"{hour:02d}:{minute:02d}" if type(hour) is int and type(minute) is int
          else "an unknown time (the plist is damaged: `hearth schedule install` rewrites it)")
    print(f"Scheduled at {at} as {state['user']} "
          f"({'loaded' if state['loaded'] else 'not loaded — try reinstalling'})")
    print(f"  agent: {state['path']}")
    print(f"  log:   {state['log']}")
    return 0


def cmd_app(args: argparse.Namespace) -> int:
    """The menu-bar app: build and install it, start it, remove it, or say how it is."""
    from . import menubar

    if args.action == "install":
        print("Building the menu-bar app on this Mac (about 10 s the first time)…", flush=True)
        try:
            done = menubar.install(force=args.force)
        except menubar.AppError as e:
            print(f"Could not install the menu-bar app: {e}", file=sys.stderr)
            return 1
        except RuntimeError as e:                    # launchctl refused the app's login item
            print(f"The app is in place, but macOS wouldn't load its login item ({e}).",
                  file=sys.stderr)
            return 1
        except OSError as e:
            where = f" ({e.filename})" if e.filename else ""
            print(f"Could not install the menu-bar app: {e.strerror or e}{where}",
                  file=sys.stderr)
            return 1
        print(("Built and installed" if done.built else "Already up to date")
              + f" in {done.seconds:.0f} s. Look for the flame in the menu bar.")
        print(f"  app:        {done.bundle}")
        print(f"  login item: {done.agent} (starts it when you log in)")
        print(f"  its helper: {menubar.helper_agent_path()} (started only when the menu acts)")
        print("  The app holds no macOS permissions. It reads Hearth's status file and asks "
              "launchd whether the nightly job is loaded; running a card, Run now and switching "
              "the nightly run back on are done by the helper, as the same Python as the "
              "nightly job.")
        print("  Quit it from its menu; `hearth app open` starts it again, "
              "`hearth app uninstall` removes both.")
        if done.helper_problem:
            print(f"\n  ! macOS wouldn't load the helper ({done.helper_problem}). The menu shows "
                  "everything, but can't act until it loads: it may be switched off in System "
                  "Settings → General → Login Items & Extensions; `hearth app install` again "
                  "retries.", file=sys.stderr)
            return 1
        return 0

    if args.action == "uninstall":
        removed = menubar.uninstall()
        print("Menu-bar app removed." if removed else "The menu-bar app wasn't installed.")
        return 0

    if args.action == "open":
        try:
            started = menubar.open_app()
        except RuntimeError as e:
            print(f"macOS wouldn't start the menu-bar app: {e}", file=sys.stderr)
            return 1
        if not started:
            print("The menu-bar app isn't installed. Add it with `hearth app install`.")
            return 1
        print("Started the menu-bar app.")
        return 0

    state = menubar.app_status()
    if not state["installed"] and not state["agent"]:
        print("The menu-bar app isn't installed. Add it with `hearth app install`.")
        return 0
    print(f"Menu-bar app: {state['bundle']}")
    problems = []
    if not state["installed"]:
        problems.append("the app is missing (its login item is still there)")
    elif not state["trusted"]:
        problems.append("the app there isn't one Hearth built, or its signature is broken")
    elif state["current"] is False:
        problems.append("it is out of date")
    if not state["agent"]:
        problems.append("it isn't set to start at login")
    elif state["loaded"] is False:
        problems.append("its login item isn't loaded")
    if not state["helper"]:
        problems.append("its helper (which runs cards for it) isn't set up")
    elif state["helper_loaded"] is False:
        problems.append("its helper (which runs cards for it) isn't loaded: if it's switched off "
                        "in System Settings → General → Login Items & Extensions, switch it on")
    for problem in problems:
        print(f"  ! {problem}")
    if problems:
        print("  → `hearth app install` fixes this.")
        return 1
    print("  installed, up to date, starts at login")
    print(f"  log: {state['log']}")
    return 0


def cmd_wipe(args: argparse.Namespace) -> int:
    import shutil

    from . import menubar, scheduler

    cfg = config.load()
    targets = [config.data_dir()]
    if args.notes:
        targets.append(cfg.kb_dir)
    existing = [t for t in targets if t.exists()]
    if not existing and not scheduler.installed() and not menubar.installed():
        print("Nothing to remove.")
        return 0

    print("This will permanently delete:")
    for t in existing:
        print(f"  {t}")
    if scheduler.installed():
        print(f"  the nightly run ({scheduler.plist_path()})")
    if menubar.installed():
        print(f"  the menu-bar app and its login item ({menubar.agent_path()})")
    if not args.notes and cfg.kb_dir.exists():
        print(f"\nYour notes in {cfg.kb_dir} will be KEPT (use --notes to delete them too).")
    if not args.yes:
        try:
            answer = input("\nType 'wipe' to confirm: ").strip().lower()
        except EOFError:
            answer = ""
        if answer != "wipe":
            print("Nothing was deleted.")
            return 0

    scheduler.uninstall()
    menubar.uninstall()
    for t in existing:
        shutil.rmtree(t, ignore_errors=True)
    print("Done. Hearth is back to a clean slate; `hearth init` starts again.")
    return 0


def _regroup(args: argparse.Namespace, cfg, store) -> int:
    from . import regroup
    from .llm import LocalLLMError, OllamaClient

    model = OllamaClient(cfg.local)
    say = lambda m: print(f"  {m}", flush=True)  # noqa: E731
    try:
        if args.reset:
            done = regroup.reset(cfg, store, model, progress=say)
            print(f"Undone: {done['aliases_removed']} merge(s) removed, "
                  f"{len(done['restored'])} archived note(s) restored.")
            return 0

        if args.show:
            proposal = regroup.load()
            if proposal is None:
                print("No proposal yet. Run `hearth kb regroup` first.", file=sys.stderr)
                return 1
            print(f"Saved proposal: {proposal.before} topics → {proposal.after}\n")
            for line in regroup.describe(proposal, limit=50):
                print(line)
            print("\nApply with `hearth kb regroup --apply`.")
            return 0

        if args.apply:
            proposal = regroup.load()
            if proposal is None:
                print("No proposal yet. Run `hearth kb regroup` first.", file=sys.stderr)
                return 1
            done = regroup.apply(cfg, store, proposal, model, progress=say)
            print(f"Applied: {done['merged']} topic(s) merged into {proposal.after} "
                  f"({proposal.before} before).")
            print(f"  {len(done['archived'])} untouched old note(s) moved to "
                  f"{cfg.kb_dir / regroup.ARCHIVE} (restorable)")
            if done["kept_with_link"]:
                print(f"  {len(done['kept_with_link'])} note(s) you had edited were kept, with a "
                      "'merged into' link")
            print("Undo any time with `hearth kb regroup --reset`.")
            return 0

        print("Asking the local model for broader themes (nothing changes yet)...", flush=True)
        proposal = regroup.propose(store, model, progress=say)
    except regroup.RegroupError as e:
        print(f"Could not regroup: {e}", file=sys.stderr)
        return 1
    except LocalLLMError as e:
        print(f"Could not regroup: {e}", file=sys.stderr)
        return 1

    path = regroup.save(proposal)
    print(f"\nProposal: {proposal.before} topics → {proposal.after}. Saved to {path}\n")
    for line in regroup.describe(proposal):
        print(line)
    print("\nNothing has changed yet. Apply with `hearth kb regroup --apply`, "
          "or run `hearth kb regroup` again for a different proposal.")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    path = config.config_path()
    if args.action == "path":
        print(path)
        return 0
    if not path.exists():
        print("No config file yet. Run `hearth init` first.", file=sys.stderr)
        return 1
    added, skipped, backup = config.update_file(path, dry_run=args.dry_run)
    if not added and not skipped:
        print("Your config already has every setting. Nothing to add.")
        return 0
    if added:
        verb = "Would add" if args.dry_run else "Added"
        print(f"{verb} {len(added)} setting(s) to {path}:")
        for item in added:
            print(f"  + {item.describe()}")
        if args.dry_run:
            print("\nNothing was changed. Run `hearth config update` to add them.")
        else:
            print("\nHearth behaves exactly as before: each new setting has the value it was "
                  f"already using. Your values and comments were not touched. Backup: {backup}")
    if skipped:
        print(f"\n{len(skipped)} setting(s) could not be placed safely in your file (for example "
              "because that part is written as an inline or dotted table), so they were left out. "
              "Hearth uses their usual values anyway; add them by hand if you want to change them:")
        for item in skipped:
            print(f"  · {item.describe()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hearth", description="Local-first personal AI.")
    p.add_argument("--version", action="version", version=f"hearth {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create ~/.hearth with a default config and database")
    s.add_argument("--force", action="store_true", help="overwrite an existing config")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("doctor", help="check your setup (read-only)")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("egress", help="show everything that was sent to a cloud model")
    s.add_argument("-n", "--limit", type=int, default=50)
    s.add_argument("-v", "--verbose", action="store_true", help="show redacted previews")
    s.set_defaults(func=cmd_egress)

    s = sub.add_parser("redact", help="redact stdin and print the result (try the redactor)")
    s.set_defaults(func=cmd_redact)

    s = sub.add_parser("sources", help="show data sources, list chats, preview items")
    s.add_argument("action", nargs="?", default="status", choices=["status", "chats", "preview"])
    s.add_argument("name", nargs="?", default="files", help="source name (chats/preview)")
    s.add_argument("-n", "--limit", type=int, default=20)
    s.set_defaults(func=cmd_sources)

    s = sub.add_parser("ingest", help="read new data and triage it with the local model")
    s.add_argument("--source", action="append", choices=list(config.SOURCE_NAMES),
                   help="only this source (repeatable)")
    s.add_argument("--limit", type=int, help="stop after triaging this many items")
    s.set_defaults(func=cmd_ingest)

    s = sub.add_parser("items", help="list what Hearth has kept (redacted summaries)")
    s.add_argument("-n", "--limit", type=int, default=30)
    s.add_argument("--source", choices=list(config.SOURCE_NAMES))
    s.set_defaults(func=cmd_items)

    s = sub.add_parser("kb", help="build or inspect the Markdown knowledge base")
    s.add_argument("action", nargs="?", default="build",
                   choices=["build", "status", "open", "topics", "regroup"])
    s.add_argument("--rebuild", action="store_true",
                   help="re-render every note and refresh every overview")
    s.add_argument("--restore", action="store_true",
                   help="recreate notes you previously deleted")
    s.add_argument("--apply", action="store_true", help="regroup: apply the saved proposal")
    s.add_argument("--reset", action="store_true", help="regroup: undo all merges")
    s.add_argument("--show", action="store_true", help="regroup: show the saved proposal")
    s.add_argument("-n", "--limit", type=int, default=40, help="topics: how many to list")
    s.set_defaults(func=cmd_kb)

    s = sub.add_parser("cards", help="proactive suggestions you approve one by one")
    s.add_argument("action", nargs="?", default="list",
                   choices=["list", "make", "show", "fire", "dismiss", "edit", "retry"])
    s.add_argument("id", nargs="?", type=int)
    s.add_argument("--days", type=int, default=21, help="how far back to look (make)")
    s.add_argument("--set", action="append", help="key=value (edit)")
    s.add_argument("--yes", action="store_true", help="skip the confirmation (fire)")
    s.add_argument("--failed", action="store_true", help="list the cards that failed")
    s.add_argument("--dry-run", action="store_true", help="show what would happen (fire)")
    s.set_defaults(func=cmd_cards)

    s = sub.add_parser("find", help="what Hearth already knows about something")
    s.add_argument("words", nargs="*", help="what to look for")
    s.add_argument("-n", "--limit", type=int, default=10, help="results per section")
    s.set_defaults(func=cmd_find)

    s = sub.add_parser("sidekick", help="the one key that opens Hearth's panel")
    s.add_argument("action", nargs="?", choices=["show", "key"])
    s.add_argument("combo", nargs="*", help="e.g. cmd-shift-space")
    s.add_argument("--off", action="store_true", help="register no key at all")
    s.set_defaults(func=cmd_sidekick)

    s = sub.add_parser("audit", help="every action Hearth has carried out")
    s.add_argument("-n", "--limit", type=int, default=50)
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(func=cmd_audit)

    s = sub.add_parser("mcp", help="let AI apps read your knowledge base, locally")
    s.add_argument("action", nargs="?", default="serve",
                   choices=["serve", "config", "check", "log"])
    s.add_argument("--client", default="default", help="which [mcp.clients.*] rules to use")
    s.add_argument("-n", "--limit", type=int, default=30)
    s.set_defaults(func=cmd_mcp)

    s = sub.add_parser("serve", help="open the local dashboard in your browser")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-open", action="store_true", help="don't open a browser window")
    s.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--idle-minutes", type=float, default=10.0, help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("run", help="one full pass: read, triage, knowledge base, cards")
    s.add_argument("--scheduled", action="store_true",
                   help="respect the power rules (used by the nightly job)")
    s.add_argument("--skip-ingest", action="store_true")
    s.add_argument("--skip-kb", action="store_true")
    s.add_argument("--skip-cards", action="store_true")
    s.add_argument("-q", "--quiet", action="store_true")
    s.add_argument("--origin", choices=["nightly", "manual", "dashboard", "menubar"],
                   help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("status", help="is Hearth running? last runs, nightly job, warnings")
    s.add_argument("--json", action="store_true", help="the full status document")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("schedule", help="run Hearth every night (as you, no root)")
    s.add_argument("action", nargs="?", default="status",
                   choices=["status", "install", "uninstall"])
    s.set_defaults(func=cmd_schedule)

    s = sub.add_parser("app", help="Hearth in the menu bar: install, open, remove, status")
    s.add_argument("action", nargs="?", default="status",
                   choices=["status", "install", "uninstall", "open"])
    s.add_argument("--force", action="store_true", help="install: rebuild even if up to date")
    s.set_defaults(func=cmd_app)

    s = sub.add_parser("config", help="bring your config file up to date with new settings")
    s.add_argument("action", nargs="?", default="update", choices=["update", "path"])
    s.add_argument("--dry-run", action="store_true", help="show what would be added")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("wipe", help="delete everything Hearth stores")
    s.add_argument("--notes", action="store_true", help="delete the knowledge base too")
    s.add_argument("--yes", action="store_true", help="skip the confirmation")
    s.set_defaults(func=cmd_wipe)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except config.ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
