"""``python -m app.initiatives.i13.verdict_preview load --file X.csv`` / ``clear``.

Runs against whatever ``DATABASE_URL`` points at -- non-prod, for this. Load
replaces every row; clear empties the table. Nothing else is touched.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.initiatives.i13.verdict_preview import store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.initiatives.i13.verdict_preview")
    sub = parser.add_subparsers(dest="command", required=True)
    load = sub.add_parser("load", help="replace the table's rows with a prod preview CSV")
    load.add_argument("--file", required=True, type=Path)
    load.add_argument(
        "--exclude",
        default=None,
        help="material series (or numbers) to leave out, comma-separated; default I13_VERDICT_PREVIEW_EXCLUDE_PREFIXES",
    )
    sub.add_parser("clear", help="empty the table")
    args = parser.parse_args(argv)

    with get_sessionmaker()() as db:
        if args.command == "clear":
            print(f"Cleared {store.clear(db)} rows from i13_verdict_preview.")
            return 0
        raw = args.exclude if args.exclude is not None else get_settings().i13_verdict_preview_exclude_prefixes
        prefixes = tuple(p.strip() for p in raw.split(",") if p.strip())
        result = store.load(db, args.file, prefixes)
    print(f"Loaded {result.loaded} rows from {args.file.name} into i13_verdict_preview.")
    print(f"  left out (material series {', '.join(prefixes) or 'none'}): {result.left_out}; unreadable: {result.skipped}")
    print("  outcomes: " + ", ".join(f"{k} {n}" for k, n in result.outcomes.most_common()))
    print(f"  could have saved: R {result.saving_value:,.0f} from {result.with_saving} reservations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
