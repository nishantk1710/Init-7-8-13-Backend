"""Load an export into ``i8_register_import``; the reads the register serves.

``load`` streams the export file once, never whole: the payload goes in with
the run, then the verdicts follow in batches. Only when every row is in is the
run marked ``ready`` -- the moment the register switches to it -- and older
runs are deleted. A load that dies half way leaves a ``loading`` run that
nothing serves, so the register goes on showing what it showed before.
"""

from __future__ import annotations

import base64
import gzip
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.initiatives.i8 import register_import
from app.models.i8_register_import import RegisterImportRun as Run
from app.models.i8_register_import import RegisterImportVerdict as Verdict

logger = get_logger(__name__)

BATCH = 1000


@dataclass
class LoadResult:
    run_id: int = 0
    source: str = ""
    lines: int = 0
    verdicts: int = 0
    payload_bytes: int = 0
    reference_date: date | None = None


def read_lines(path: Path) -> Iterator[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)


def _dt(raw):
    return datetime.fromisoformat(raw) if raw else None


def _date(raw):
    return date.fromisoformat(raw) if raw else None


def load(db: Session, path: Path, *, source: str | None = None, progress=print) -> LoadResult:
    """Replace what the register serves for this source with the file's rows."""
    from app.initiatives.i8.snapshot_store import codec

    meta: dict | None = None
    run: Run | None = None
    pending: list[dict] = []
    verdicts = 0
    end: dict | None = None

    for record in read_lines(path):
        kind = record.get("kind")

        if kind == "meta":
            meta = record
            if meta.get("codec_version") != codec.CODEC_VERSION:
                raise SystemExit(
                    f"{path} holds a codec v{meta.get('codec_version')} snapshot and this code "
                    f"reads v{codec.CODEC_VERSION}. Re-export it from a database served by this "
                    "build; a payload of another shape cannot be decoded, only mis-decoded."
                )
            continue

        if kind == "snapshot":
            if meta is None:
                raise SystemExit(f"{path} has a snapshot before its meta line.")
            payload = base64.b64decode(record["payload"])
            run = Run(
                status=register_import.LOADING,
                source=source or meta.get("source") or "prod",
                exported_at=_dt(meta.get("exported_at")) or datetime.now(),
                reference_date=_date(meta.get("reference_date")),
                snapshot_built_at=_dt(meta.get("snapshot_built_at")),
                snapshot_version=meta.get("snapshot_version"),
                codec_version=meta["codec_version"],
                payload=payload,
                payload_bytes=len(payload),
                lines=meta.get("lines") or 0,
                verdicts=0,
                source_file=str(path)[:260],
            )
            db.add(run)
            db.commit()
            progress(f"Run {run.id} loading: {len(payload) / 1e6:.1f} MB snapshot in")
            continue

        if kind == "verdict":
            if run is None:
                raise SystemExit(f"{path} has a verdict before its snapshot.")
            pending.append(
                {
                    "run_id": run.id,
                    "requisition": record["requisition"],
                    "requisition_item": record["requisition_item"],
                    "payload": json.dumps(record["fields"]),
                }
            )
            if len(pending) >= BATCH:
                db.execute(Verdict.__table__.insert(), pending)
                db.commit()
                verdicts += len(pending)
                pending.clear()
            continue

        if kind == "end":
            end = record

    if run is None:
        raise SystemExit(f"{path} carried no snapshot.")
    if end is None:
        # Her loader's rule, and a good one: a file with no end line is a
        # transfer that stopped, and loading it would publish half a register
        # as if it were whole.
        db.delete(run)
        db.commit()
        raise SystemExit(f"{path} has no end line -- it is incomplete. Nothing was loaded.")

    if pending:
        db.execute(Verdict.__table__.insert(), pending)
        db.commit()
        verdicts += len(pending)

    if verdicts != (end.get("verdicts") or 0):
        db.delete(run)
        db.commit()
        raise SystemExit(
            f"{path} said {end.get('verdicts')} verdicts and {verdicts} were read. Nothing was loaded."
        )

    # Ready first, THEN drop the old: a reader between the two statements finds
    # the new run, never no run at all.
    db.execute(update(Run).where(Run.id == run.id).values(status=register_import.READY, verdicts=verdicts))
    db.commit()
    superseded = db.execute(
        delete(Run).where(Run.source == run.source, Run.id != run.id)
    ).rowcount
    db.commit()
    register_import.forget()

    progress(f"Run {run.id} ready; {superseded or 0} older run(s) removed")
    return LoadResult(
        run_id=run.id,
        source=run.source,
        lines=run.lines,
        verdicts=verdicts,
        payload_bytes=run.payload_bytes or 0,
        reference_date=run.reference_date,
    )


def clear(db: Session) -> int:
    """Empty both tables. The register goes back to this environment's data."""
    removed = db.execute(delete(Run)).rowcount or 0
    db.commit()
    register_import.forget()
    return removed


def runs(db: Session) -> list[Run]:
    return list(db.execute(select(Run).order_by(Run.id)).scalars())
