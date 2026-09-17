"""Command-line entry point: `hearth <command>`."""

from __future__ import annotations

import argparse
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
                n = len(cfg.source(name).include_chats)
                extra = f"  ({n} chat{'s' if n != 1 else ''} opted in)"
            print(f" {'on ' if enabled else 'off'}  {name:<9} {state}{extra}")
        print("\nEnable sources in ~/.hearth/config.toml. Chat sources read only the chats you "
              "list in include_chats (see `hearth sources chats imessage`).")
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
            print(f"Chats in {name} (messages in the last {cfg.source(name).days} days). "
                  f"Add a name or number to [sources.{name}] include_chats to opt in.\n")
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
            print("Grant Full Disk Access to the app running Hearth in System Settings → "
                  "Privacy & Security.", file=sys.stderr)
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

    print(f"Triaging locally with {cfg.local.model}. The first item can take a couple of "
          "minutes while the model loads.\n")
    with Store() as store:
        try:
            result = pipeline.ingest(cfg, store, model, only=args.source or None,
                                     limit=args.limit, progress=progress)
        except KeyboardInterrupt:
            print("\nStopped. Progress so far is saved.")
            return 130
    c = result.counters
    print(f"\nKept {c['keep']}, junk {c['junk']}, sensitive {c['sensitive']}, "
          f"unchanged {c['unchanged']}.")
    if result.stopped_early:
        print(f"Stopped at --limit {args.limit}; run again to continue.")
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
    s.add_argument("action", nargs="?", default="build", choices=["build", "status", "open"])
    s.add_argument("--rebuild", action="store_true",
                   help="re-render every note and refresh every overview")
    s.add_argument("--restore", action="store_true",
                   help="recreate notes you previously deleted")
    s.set_defaults(func=cmd_kb)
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
