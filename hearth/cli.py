"""Command-line entry point: `hearth <command>`."""

from __future__ import annotations

import argparse
import sys

from . import __version__, config, doctor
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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hearth", description="Local-first personal AI.")
    p.add_argument("--version", action="version", version=f"hearth {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create ~/.hearth with a default config and database")
    s.add_argument("--force", action="store_true", help="overwrite an existing config")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("doctor", help="check your setup (read-only)")
    s.set_defaults(func=cmd_doctor)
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
