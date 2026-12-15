"""Serving another environment's Repair Register here -- the read side.

The API asks this module two questions, and both answer ``None`` unless an
import is switched on AND loaded AND decodable by this code. A ``None`` is
never an error: it means "serve this environment's own data", which is what
every request that does not ask for a source gets anyway.

See ``app/models/i8_register_import.py`` for why a snapshot is stored rather
than a row per register line.

The decode is cached per run
----------------------------
Decoding a register payload is the same work the stored snapshot does once at
start-up -- too much to repeat per request, and the payload never changes once
its run is ``ready`` (a new load is a new run, with a new id). So the decoded
snapshot is held against the run id it came from and dropped when a newer run
replaces it. One cache entry: a second one would only ever hold a run nothing
can ask for any more.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.i8_register_import import RegisterImportRun, RegisterImportVerdict

logger = get_logger(__name__)

READY, LOADING, FAILED = "ready", "loading", "failed"

_lock = threading.Lock()
_cached_run_id: int | None = None
_cached_snapshot: Any = None


def enabled() -> bool:
    from app.core.config import get_settings

    return get_settings().i8_register_import_enabled


def ready_run(db: Session, source: str | None) -> RegisterImportRun | None:
    """The run ``source`` should be served from, or ``None``.

    ``source`` is matched rather than trusted: the page sends a name and this
    decides whether there is anything by that name to serve. A run stored by
    code of another shape is passed over here -- not raised -- so a codec bump
    makes the page fall back to live data instead of failing every request.
    """
    if not source or not enabled():
        return None

    from app.initiatives.i8.snapshot_store import codec

    run = db.execute(
        select(RegisterImportRun)
        .where(
            RegisterImportRun.status == READY,
            RegisterImportRun.source == source,
            RegisterImportRun.codec_version == codec.CODEC_VERSION,
        )
        .order_by(RegisterImportRun.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return run


def snapshot_for(db: Session, source: str | None):
    """The imported register as a ``Snapshot``, or ``None`` to serve live."""
    run = ready_run(db, source)
    if run is None or not run.payload:
        return None
    return decoded(run)


def decoded(run: RegisterImportRun):
    global _cached_run_id, _cached_snapshot

    with _lock:
        if _cached_run_id == run.id and _cached_snapshot is not None:
            return _cached_snapshot

    from app.initiatives.i8.snapshot_store import codec

    try:
        snapshot = codec.decode(run.payload)
    except Exception:
        # A payload this code cannot read is a reason to serve live data, not
        # a reason to fail the request. ready_run already filters on the codec
        # version, so reaching here means the payload itself is damaged.
        logger.exception("I08 register import: run %s could not be decoded; serving live data", run.id)
        return None

    with _lock:
        _cached_run_id, _cached_snapshot = run.id, snapshot
    return snapshot


def forget() -> None:
    """Drop the cache. Called after a load or a clear in this process."""
    global _cached_run_id, _cached_snapshot

    with _lock:
        _cached_run_id, _cached_snapshot = None, None


# --- the verdicts ----------------------------------------------------------


def _decode_value(value):
    if isinstance(value, dict):
        if "__dec__" in value:
            return Decimal(value["__dec__"])
        if "__dt__" in value:
            return datetime.fromisoformat(value["__dt__"])
        if "__d__" in value:
            return date.fromisoformat(value["__d__"])
    return value


def encode_value(value):
    """The inverse, used by the export. Decimals travel as strings."""
    if isinstance(value, Decimal):
        return {"__dec__": str(value)}
    if isinstance(value, datetime):
        return {"__dt__": value.isoformat()}
    if isinstance(value, date):
        return {"__d__": value.isoformat()}
    return value


def verdicts_for(
    db: Session, run: RegisterImportRun, keys: list[tuple[str, str]]
) -> dict[tuple[str, str], Any]:
    """The stored verdicts for one page of the register, by key.

    Built as transient ``AssistantVerdictRecord`` objects and never added to
    the session: the register reads a verdict through its attributes, and
    giving it the real class means the column, the filter and the summary all
    read an import exactly as they read this environment's own rows. They are
    not persisted -- ``i8_assistant_verdict`` belongs to this environment.
    """
    if not keys:
        return {}

    wanted = set(keys)
    rows = db.execute(
        select(RegisterImportVerdict).where(
            RegisterImportVerdict.run_id == run.id,
            RegisterImportVerdict.requisition.in_(sorted({k[0] for k in wanted})),
        )
    ).scalars()

    out: dict[tuple[str, str], Any] = {}
    for row in rows:
        key = (row.requisition, row.requisition_item)
        if key not in wanted:
            # The query narrows on the requisition alone -- one PR can carry
            # several items, and only the asked-for ones belong on this page.
            continue
        out[key] = _record(row)
    return out


def _record(row):
    """One imported verdict, in the shape the register reads.

    Through the live path's own converter, not straight out of the columns.
    The register reads ``findings`` and ``rule_codes``, which are not columns
    at all -- ``findings_json`` is parsed and ``rule_codes`` is split on the
    way out -- so a record built from the columns alone raises AttributeError
    the moment a JUDGED row reaches the page. Sharing the converter means an
    imported verdict cannot drift from a live one.
    """
    from app.initiatives.i8.assistant_verdict import store as verdict_store
    from app.models.i8_assistant_verdict import AssistantVerdictRecord

    fields = {k: _decode_value(v) for k, v in json.loads(row.payload).items()}
    return verdict_store.of_record(AssistantVerdictRecord(**fields))


def all_verdicts_for(db: Session, run: RegisterImportRun) -> dict[tuple[str, str], Any]:
    """Every stored verdict of this run, keyed as the register looks them up.

    The register reads the whole set when it filters or sorts on a verdict:
    both need a value for every matching row before the page is cut. An import
    is a few thousand rows, the same order as the live table this stands in
    for, and the caller already reads it at most once per request.
    """
    rows = db.execute(
        select(RegisterImportVerdict).where(RegisterImportVerdict.run_id == run.id)
    ).scalars()
    return {(r.requisition, r.requisition_item): _record(r) for r in rows}


@dataclass(frozen=True)
class Summary:
    """What the page needs to decide which source to ask for."""

    source: str
    exported_at: datetime | None
    reference_date: date | None
    lines: int
    verdicts: int


def summary(db: Session, source: str = "prod") -> Summary | None:
    run = ready_run(db, source)
    if run is None:
        return None
    return Summary(
        source=run.source,
        exported_at=run.exported_at,
        reference_date=run.reference_date,
        lines=run.lines,
        verdicts=run.verdicts,
    )
