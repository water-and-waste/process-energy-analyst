"""Command line: python -m energy_analyst {inventory,metrics,drivers,daily} [--db OPSTXAUSTI ...] [--as-of 2026-12-01]"""

from __future__ import annotations

import argparse
from datetime import date

from .drivers import run_drivers
from .inventory import run_inventory
from .pipeline import run_metrics
from .settings import Settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="energy_analyst")
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory", help="Read-only inventory of energy, flow and context data in every WIMS database")
    inv.add_argument("--db", nargs="*", help="Limit to these database names")
    inv.add_argument("--as-of", type=date.fromisoformat, help="Last day to include (default: yesterday)")
    inv.add_argument("--workers", type=int, default=3, help="Databases read in parallel (default 3)")
    met = sub.add_parser("metrics", help="Daily kWh/MG, seasonal baseline, wet weather and anomalies for every site")
    met.add_argument("--db", nargs="*", help="Limit to these database names")
    met.add_argument("--as-of", type=date.fromisoformat, help="Last day to include (default: yesterday)")
    met.add_argument("--workers", type=int, default=4)
    drv = sub.add_parser("drivers", help="Driver analysis on the latest metrics run (no WIMS access)")
    drv.add_argument("--db", nargs="*", help="Limit to these database names")
    drv.add_argument("--as-of", type=date.fromisoformat, help="Use the latest metrics run on or before this date")
    daily = sub.add_parser("daily", help="Inventory, metrics, then drivers: the scheduled daily run")
    daily.add_argument("--as-of", type=date.fromisoformat)
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.command == "inventory":
        run_inventory(settings, databases=args.db, as_of=args.as_of, workers=args.workers)
    elif args.command == "metrics":
        run_metrics(settings, as_of=args.as_of, workers=args.workers, databases=args.db)
    elif args.command == "drivers":
        run_drivers(settings, as_of=args.as_of, databases=args.db)
    elif args.command == "daily":
        run_inventory(settings, as_of=args.as_of)
        out = run_metrics(settings, as_of=args.as_of)
        run_drivers(settings, as_of=date.fromisoformat(out.name))


if __name__ == "__main__":
    main()
