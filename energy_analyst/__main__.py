"""Command line: python -m energy_analyst inventory [--db OPSTXAUSTI ...] [--as-of 2026-12-01] [--workers 3]"""

from __future__ import annotations

import argparse
from datetime import date

from .inventory import run_inventory
from .settings import Settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="energy_analyst")
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory", help="Read-only inventory of energy, flow and context data in every WIMS database")
    inv.add_argument("--db", nargs="*", help="Limit to these database names")
    inv.add_argument("--as-of", type=date.fromisoformat, help="Last day to include (default: yesterday)")
    inv.add_argument("--workers", type=int, default=3, help="Databases read in parallel (default 3)")
    args = parser.parse_args()
    if args.command == "inventory":
        run_inventory(Settings.from_env(), databases=args.db, as_of=args.as_of, workers=args.workers)


if __name__ == "__main__":
    main()
