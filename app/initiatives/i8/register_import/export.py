"""``export``: another environment's Repair Register, written to a file. READ-ONLY.

Runs against whatever ``DATABASE_URL`` points at and never writes to it: the
session is rolled back and closed, and the one thing that would write -- a
snapshot build -- is refused unless ``--build`` is passed for a database the
operator owns.

Where the register comes from
-----------------------------
The newest **ready** ``i8_snapshot_run`` whose ``codec_version`` matches this
code. That last clause is the whole reason this file reads a stored snapshot
rather than asking prod's API for its rows: prod runs well behind ``dev``, so
prod's register route does not serve the columns this one has, and prod's own
stored payload is of a shape this code will not decode. The source therefore
has to be a database that holds the data you want AND is served by this code.

In practice that is non-prod once prod's ``raw_*`` have been loaded into it, or
a local copy of the same export. Pointing this at prod and passing ``--build``
would write a snapshot into the client's production database; it is refused
without the flag for exactly that reason, and the flag should not be used
there.

The file (``.jsonl.gz``): a ``meta`` line, one ``snapshot`` line carrying the
payload base64-encoded, one ``verdict`` line per stored assistant verdict, and
an ``end`` line with the counts -- the loader refuses a file without it, so a
transfer cut in half cannot be loaded as if it were whole.
"""

from __future__ import annotations

import base64
import gzip
import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select


def token_session(login: str, tenant: str | None):
    """A read session on DATABASE_URL signed in with an Entra token fetched
    here -- see ``app.integrations.azure.sql_token``."""
    from app.integrations.azure.sql_token import token_session as _token_session

    return _token_session(login, tenant)


def _source_run(db, *, build: bool, progress=print):
    """The stored snapshot to export, building one first only if allowed."""
    from app.initiatives.i8.snapshot_store import codec, store

    run = store.latest_ready(db)
    if run is not None and run.codec_version == codec.CODEC_VERSION:
        return run

    if run is None:
        why = "this database has no ready snapshot stored"
    else:
        why = (
            f"the stored snapshot is codec v{run.codec_version} and this code reads "
            f"v{codec.CODEC_VERSION}"
        )
    if not build:
        raise SystemExit(
            f"Nothing to export: {why}.\n"
            "  Point DATABASE_URL at a database that holds the data you want AND is\n"
            "  served by this code, then either let its app build a snapshot or re-run\n"
            "  with --build. Do NOT pass --build against production: a build WRITES."
        )

    progress("No usable stored snapshot; building one (this WRITES to the database)...")
    from app.initiatives.i8.snapshot_store.__main__ import build as run_build

    if run_build("register import export", force=True) != 0:
        raise SystemExit("The snapshot build failed; nothing was exported.")
    db.expire_all()
    run = store.latest_ready(db)
    if run is None:
        raise SystemExit("The build reported success but stored no ready snapshot.")
    return run


def _verdict_rows(db, progress=print):
    """Every stored verdict that a register line could be matched to.

    A row with no requisition item is left out: the register keys a verdict by
    the PR number AND its item, so a row missing the item could never be
    matched -- carrying it would only make the file bigger and invite a lookup
    that matched the wrong line.
    """
    from app.initiatives.i8.register_import import encode_value
    from app.models.i8_assistant_verdict import AssistantVerdictRecord

    columns = [c.name for c in AssistantVerdictRecord.__table__.columns if c.name != "id"]
    kept = 0
    skipped = 0
    for row in db.execute(select(AssistantVerdictRecord)).scalars():
        if not row.requisition or not row.requisition_item:
            skipped += 1
            continue
        kept += 1
        yield {
            "requisition": row.requisition,
            "requisition_item": row.requisition_item,
            "fields": {c: encode_value(getattr(row, c)) for c in columns},
        }
    progress(f"Verdicts: {kept:,} exported" + (f", {skipped:,} with no PR item left out" if skipped else ""))


def export(
    db,
    out: Path,
    *,
    source: str = "prod",
    build: bool = False,
    progress=print,
) -> int:
    from app.initiatives.i8.snapshot_store import codec, store

    run = _source_run(db, build=build, progress=progress)
    snapshot = store.load(run)
    lines = len(getattr(snapshot, "lines", ()) or ())
    purchases = len(getattr(snapshot, "purchase_lines", ()) or ())
    progress(
        f"Snapshot v{run.version}: {lines:,} repair lines, {purchases:,} purchase lines, "
        f"reference date {run.reference_date}, built {run.built_at}, "
        f"{(run.payload_bytes or 0) / 1e6:.1f} MB"
    )

    verdicts = 0
    out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "kind": "meta",
                    "source": source,
                    "exported_at": datetime.now(timezone.utc).isoformat(),
                    "codec_version": codec.CODEC_VERSION,
                    "snapshot_version": run.version,
                    "reference_date": run.reference_date.isoformat() if run.reference_date else None,
                    "snapshot_built_at": run.built_at.isoformat() if run.built_at else None,
                    "lines": lines + purchases,
                }
            )
            + "\n"
        )
        f.write(
            json.dumps({"kind": "snapshot", "payload": base64.b64encode(run.payload).decode("ascii")})
            + "\n"
        )
        for record in _verdict_rows(db, progress=progress):
            verdicts += 1
            f.write(json.dumps({"kind": "verdict", **record}) + "\n")
        f.write(json.dumps({"kind": "end", "lines": lines + purchases, "verdicts": verdicts}) + "\n")

    progress(f"Wrote {out} ({out.stat().st_size / 1e6:.1f} MB): {lines + purchases:,} lines, {verdicts:,} verdicts")
    return 0
