"""By hand::

    python -m app.initiatives.i8.register_import export --out prod_register.jsonl.gz
        READ-ONLY against DATABASE_URL: its newest stored I08 snapshot and
        every assistant verdict, written to a file here
    python -m app.initiatives.i8.register_import load --file FILE [--source prod]
        here (non-prod, over SSH): replace what the register serves
    python -m app.initiatives.i8.register_import status
    python -m app.initiatives.i8.register_import clear

The source database has to hold the data you want AND be served by this code
-- see ``export.py`` for why prod itself cannot be the source. ``--login``
signs in with an Entra token fetched here, for running the export from a
laptop against an Azure SQL database.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.initiatives.i8.register_import")
    sub = parser.add_subparsers(dest="command", required=True)

    exp = sub.add_parser("export", help="read-only: write another environment's register to a file")
    exp.add_argument("--out", default="prod_register.jsonl.gz", type=Path)
    exp.add_argument("--source", default="prod", help="what the page calls where the rows came from")
    exp.add_argument("--login", choices=("browser", "device"), help="sign in with an Entra token fetched here")
    exp.add_argument("--tenant", help="the tenant the SQL server trusts")
    exp.add_argument(
        "--build",
        action="store_true",
        help="build a snapshot first if none is usable. This WRITES -- never against production.",
    )

    load = sub.add_parser("load", help="serve an export's register here")
    load.add_argument("--file", required=True, type=Path)
    load.add_argument("--source", help="override the name the file was exported under")

    sub.add_parser("status", help="what is loaded")
    sub.add_parser("clear", help="empty both tables")
    args = parser.parse_args(argv)

    from app.core.config import get_settings

    if args.command == "export":
        from app.initiatives.i8.register_import import export

        if args.login:
            db = export.token_session(args.login, args.tenant)
        else:
            from app.core.db import get_sessionmaker

            db = get_sessionmaker()()
        try:
            return export.export(db, args.out, source=args.source, build=args.build)
        finally:
            db.rollback()
            db.close()

    from app.core.db import get_sessionmaker
    from app.initiatives.i8.register_import import store

    with get_sessionmaker()() as db:
        if args.command == "clear":
            print(f"Cleared {store.clear(db)} run(s). The register serves this environment's data.")
            return 0

        if args.command == "status":
            found = store.runs(db)
            if not found:
                print("Nothing loaded.")
            for r in found:
                print(
                    f"run {r.id} {r.status}: {r.lines:,} {r.source} lines and {r.verdicts:,} verdicts, "
                    f"snapshot v{r.snapshot_version} (codec v{r.codec_version}) as at {r.reference_date}, "
                    f"built {r.snapshot_built_at}, exported {r.exported_at}, loaded {r.loaded_at}"
                )
            print(f"I8_REGISTER_IMPORT_ENABLED = {get_settings().i8_register_import_enabled}")
            return 0

        result = store.load(db, args.file, source=args.source)

    print(
        f"Loaded run {result.run_id}: {result.lines:,} {result.source} lines, "
        f"{result.verdicts:,} verdicts, {result.payload_bytes / 1e6:.1f} MB, as at {result.reference_date}."
    )
    print("The register serves it when the page asks with ?source=" + result.source + ".")
    return 0


if __name__ == "__main__":
    sys.exit(main())
