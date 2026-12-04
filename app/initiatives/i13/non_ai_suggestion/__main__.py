"""By hand::

    python -m app.initiatives.i13.non_ai_suggestion check
        how many Non-AI items there are, how many are sized, and the card totals
    python -m app.initiatives.i13.non_ai_suggestion backfill [--force] [--batch N]
        size every Non-AI item not sized yet, N at a time, committing each batch
    python -m app.initiatives.i13.non_ai_suggestion one RESERVATION ITEM
        size (again) one reservation item and print its working
    python -m app.initiatives.i13.non_ai_suggestion preview [--login browser|device] [--tenant ID] [--limit N] [--out FILE.csv]
        READ-ONLY, any database (prod included): size the Non-AI items and write a CSV here;
        no table, no migration, nothing written to the database (see .preview)

check / backfill / one write only ``i13_non_ai_suggestion``. They work with the
flag off, so the table can be filled before the screens show it.
"""

from __future__ import annotations

import argparse
import sys

from app.core.logging import get_logger

logger = get_logger(__name__)


def _snapshot(db):
    from app.core.config import get_settings
    from app.initiatives.i13.snapshot import get_i13_snapshot
    from app.initiatives.i13.snapshot_store import lifecycle

    if not get_settings().i13_snapshot_enabled:
        raise SystemExit("I13_SNAPSHOT_ENABLED is off: the monthly issues come from the I13 snapshot")
    return lifecycle.current(db) if lifecycle.enabled() else get_i13_snapshot()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.initiatives.i13.non_ai_suggestion")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    back = sub.add_parser("backfill")
    back.add_argument("--force", action="store_true", help="size again even rows sized with today's rule")
    back.add_argument("--batch", type=int, default=200)
    one = sub.add_parser("one")
    one.add_argument("reservation")
    one.add_argument("item")
    pre = sub.add_parser("preview", help="read-only: size the Non-AI items and write a CSV, nothing stored")
    pre.add_argument("--login", choices=("browser", "device"), help="sign in with an Entra token fetched here")
    pre.add_argument("--tenant", help="the tenant the SQL server trusts")
    pre.add_argument("--limit", type=int, help="only the newest N reservation items")
    pre.add_argument("--out", default="non_ai_preview.csv")
    args = parser.parse_args(argv)

    if args.command == "preview":
        from pathlib import Path

        from app.core.config import get_settings
        from app.core.logging import configure_logging
        from app.initiatives.i13.non_ai_suggestion import preview

        configure_logging(get_settings())  # each SAP table read prints its rows and seconds
        if args.login:
            db = preview.token_session(args.login, args.tenant)
        else:
            from app.core.db import get_sessionmaker

            db = get_sessionmaker()()
        try:
            return preview.run(db, limit=args.limit, out=Path(args.out))
        finally:
            db.rollback()
            db.close()

    from app.core.db import get_sessionmaker
    from app.initiatives.i13.non_ai_suggestion import runner, sources, store

    with get_sessionmaker()() as db:
        if args.command == "check":
            keys = sources.non_ai_keys(db)
            stored = store.versions(db)
            print(f"Non-AI items: {len(keys)}; sized: {sum(1 for k in keys if k in stored)}")
            print(store.totals(db))
            return 0

        snapshot = _snapshot(db)
        if args.command == "one":
            key = (args.reservation.strip(), args.item.strip())
            result = runner.refresh(db, snapshot, only=[key], limit=1)
            db.commit()
            print(result)
            row = store.one(db, key)
            if row is None:
                print("Nothing stored: not in RESB, deleted, or no raised date (CRDAT)")
                return 1
            print(f"{row.outcome}: reserved {row.reserved_quantity}, suggested {row.suggested}, "
                  f"saving {row.saving_value} {row.currency or ''}")
            print(row.reason)
            return 0

        total = 0
        if args.force:
            keys = sources.non_ai_keys(db)
            for i in range(0, len(keys), args.batch):
                chunk = keys[i : i + args.batch]
                result = runner.refresh(db, snapshot, force=True, limit=len(chunk), only=chunk)
                db.commit()
                total += result.sized
                print(f"{i + len(chunk)}/{len(keys)}: {result}")
        else:
            while True:
                # Each pass stores what it sized and skips what it found unsizable,
                # so the list to size shrinks every time.
                result = runner.refresh(db, snapshot, limit=args.batch)
                db.commit()
                total += result.sized
                print(result)
                if result.remaining == 0:
                    break
        print(f"Done: {total} sized")
    return 0


if __name__ == "__main__":
    sys.exit(main())
