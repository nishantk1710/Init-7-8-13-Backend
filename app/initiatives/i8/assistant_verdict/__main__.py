""""``python -m app.initiatives.i8.assistant_verdict preview [--out FILE]``.

Read-only against whatever ``DATABASE_URL`` points at. Prints the counts and
writes the per-line CSV; the counts are the part worth reading first.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from app.core.db import get_sessionmaker
from app.initiatives.i8.assistant_verdict.preview import report, run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.initiatives.i8.assistant_verdict")
    sub = parser.add_subparsers(dest="command", required=True)
    preview = sub.add_parser("preview", help="judge every line, write a CSV, print the counts")
    preview.add_argument("--out", default="assistant_verdicts.csv", type=Path)
    args = parser.parse_args(argv)

    started = time.monotonic()
    with get_sessionmaker()() as db:
        totals = run(db, args.out)

    print(report(totals))
    print(f"\n{args.out} written in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
