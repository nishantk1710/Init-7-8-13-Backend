"""By hand::

    python -m app.initiatives.i13.reservations_import export --login browser --tenant <id> --out prod_reservations.jsonl.gz
        READ-ONLY against DATABASE_URL (prod): every OAR row of its Reservations tab,
        plus the assistant savings recorded for them, written to a file here
    python -m app.initiatives.i13.reservations_import load --ledger FILE [--sizing CSV] [--exclude 1,2,3,4,9] [--since YYYY-MM-DD]
        here (non-prod, over SSH): judge every row and replace what the tab serves
    python -m app.initiatives.i13.reservations_import status
    python -m app.initiatives.i13.reservations_import clear

``--sizing`` is the "AI on the day" CSV (``python -m
app.initiatives.i13.non_ai_suggestion preview``): the stock, open PO and the
assistant's quantity the day each Non-AI reservation was created.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.initiatives.i13.reservations_import")
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export", help="read-only: write another environment's Reservations tab to a file")
    exp.add_argument("--login", choices=("browser", "device"), help="sign in with an Entra token fetched here")
    exp.add_argument("--tenant", help="the tenant the SQL server trusts")
    exp.add_argument("--out", default="prod_reservations.jsonl.gz", type=Path)
    exp.add_argument("--source", default="prod", help="what the tab calls where the rows came from")
    exp.add_argument("--limit", type=int, help="only the newest N rows (a trial run)")
    exp.add_argument("--page-size", type=int, default=1000)
    load = sub.add_parser("load", help="judge an export's rows and serve them on the Reservations tab")
    load.add_argument("--ledger", required=True, type=Path)
    load.add_argument("--sizing", type=Path, help="the Non-AI 'AI on the day' preview CSV")
    load.add_argument("--exclude", help="material series or numbers left out of the verdict; default I13_RESERVATIONS_IMPORT_EXCLUDE")
    load.add_argument("--since", help="first created date judged (YYYY-MM-DD); default the sizing file's first")
    sub.add_parser("status", help="what is loaded")
    sub.add_parser("clear", help="empty both tables")
    args = parser.parse_args(argv)

    from app.core.config import get_settings

    if args.command == "export":
        from app.initiatives.i13.reservations_import import export

        if args.login:
            db = export.token_session(args.login, args.tenant)
        else:
            from app.core.db import get_sessionmaker

            db = get_sessionmaker()()
        try:
            return export.export(db, args.out, source=args.source, limit=args.limit, page_size=args.page_size)
        finally:
            db.rollback()
            db.close()

    from app.core.db import get_sessionmaker
    from app.initiatives.i13.reservations_import import store
    from app.models.i13_reservations_import import ReservationsImportRun

    with get_sessionmaker()() as db:
        if args.command == "clear":
            print(f"Cleared {store.clear(db)} rows.")
            return 0
        if args.command == "status":
            runs = db.query(ReservationsImportRun).order_by(ReservationsImportRun.id).all()
            if not runs:
                print("Nothing loaded.")
            for r in runs:
                print(
                    f"run {r.id} {r.status}: {r.rows} {r.source} rows from {r.ledger_file} "
                    f"(snapshot v{r.snapshot_version}, SAP as of {r.sap_as_of}, exported {r.exported_at}); "
                    f"sizing {r.sizing_file or 'none'} {r.sized_from}..{r.sized_to}; loaded {r.loaded_at}"
                )
            print(f"I13_RESERVATIONS_IMPORT_ENABLED = {get_settings().i13_reservations_import_enabled}")
            return 0
        raw = args.exclude if args.exclude is not None else get_settings().i13_reservations_import_exclude
        prefixes = tuple(p.strip() for p in raw.split(",") if p.strip())
        since = date.fromisoformat(args.since) if args.since else None
        r = store.load(db, args.ledger, sizing=args.sizing, prefixes=prefixes, since=since)
    print(f"Loaded run {r.run_id}: {r.rows} rows, {r.items} reservation items.")
    print("  " + ", ".join(f"{k} {n}" for k, n in r.classes.most_common()))
    print(f"  Non-AI could have saved: R {r.non_ai_saving:,.0f} from {r.non_ai_with_saving} reservations")
    print(f"  Assistant saved:         R {r.ai_saving:,.0f} from {r.ai_with_saving} reservations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
