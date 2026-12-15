"""Load an export into ``i13_reservations_import``; the reads the Reservations tab serves.

``load`` reads the export file twice (streamed, never whole): first the meta,
the assistant records and one line per reservation item, then the rows, which
go in under a new run in batches. Only when every row is in is the run marked
``ready`` -- the moment the tab switches to it -- and older runs are deleted.
"""

from __future__ import annotations

import csv
import gzip
import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.orm import Session

from app.initiatives.i13.reservations_import import assess
from app.models.i13_reservations_import import ReservationsImportRow as Row
from app.models.i13_reservations_import import ReservationsImportRun as Run
from app.schemas.i13 import ReservationLedgerEntryResponse

#: The ``?verdict=`` values the Reservations tab filters by.
FILTERS: dict[str, tuple[str, ...]] = {
    "disagree": (assess.DISAGREE,),
    "covered": (assess.COVERED,),
    "justified": (assess.JUSTIFIED,),
    "same-higher": (assess.SAME_HIGHER,),
    "no-concern": (assess.COVERED, assess.JUSTIFIED, assess.SAME_HIGHER),
    "guide": (assess.GUIDE,),
    "not-enough": (assess.NOT_ENOUGH,),
    "not-judged": (assess.NOT_JUDGED,),
    "ai-saved": (assess.AI_SAVED,),
    "ai-no-saving": (assess.AI_NO_SAVING,),
    "ai-no-record": (assess.AI_NO_RECORD,),
}

BATCH = 1000

Key = tuple[str, str]


# --- the export file -------------------------------------------------------------


def read_lines(path: Path) -> Iterator[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)


@dataclass
class _Item:
    material: str
    created_on: date | None
    is_ai: bool
    session_id: str | None
    reserved: Decimal = Decimal(0)
    issued: Decimal = Decimal(0)


@dataclass
class LoadResult:
    run_id: int = 0
    rows: int = 0
    items: int = 0
    classes: Counter = field(default_factory=Counter)
    non_ai_saving: Decimal = Decimal(0)
    non_ai_with_saving: int = 0
    ai_saving: Decimal = Decimal(0)
    ai_with_saving: int = 0


def _day(raw) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _when(raw) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return None


def read_sizing(path: Path | None) -> tuple[dict[Key, dict], date | None, date | None]:
    """The "AI on the day" preview CSV, by reservation item, and the created
    dates it covers."""
    if path is None:
        return {}, None, None
    out: dict[Key, dict] = {}
    days: list[date] = []
    with path.open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            number, item = (r.get("reservation") or "").strip(), (r.get("item") or "").strip()
            if number and item:
                out[(number, item)] = r
                if (d := _day(r.get("raised_on"))) is not None:
                    days.append(d)
    return out, (min(days) if days else None), (max(days) if days else None)


def _key(row: dict) -> Key:
    return (str(row.get("reservation_number") or "").strip(), str(row.get("reservation_item") or "").strip())


def load(
    db: Session,
    ledger: Path,
    *,
    sizing: Path | None,
    prefixes: tuple[str, ...],
    since: date | None = None,
    progress=print,
) -> LoadResult:
    result = LoadResult()
    meta: dict = {}
    ai_records: dict[str, dict] = {}
    items: dict[Key, _Item] = {}
    ended = None
    for line in read_lines(ledger):
        kind = line.get("kind")
        if kind == "meta":
            meta = line
        elif kind == "ai":
            ai_records[line["session_id"]] = line["record"]
        elif kind == "end":
            ended = line
        elif kind == "row":
            row = line["row"]
            key = _key(row)
            item = items.get(key)
            if item is None:
                item = items[key] = _Item(
                    material=str(row.get("material") or ""), created_on=_day(row.get("created_date")),
                    is_ai=bool(row.get("session_id")), session_id=row.get("session_id"),
                )
            item.reserved = max(item.reserved, assess.dec(row.get("reservation_quantity")) or Decimal(0))
            item.issued = max(item.issued, assess.dec(row.get("issued_quantity")) or Decimal(0))
            result.rows += 1
    if ended is None or ended.get("rows") != result.rows:
        raise SystemExit(
            f"{ledger.name} is incomplete: {result.rows} rows read, the export says "
            f"{ended.get('rows') if ended else 'nothing (no end line)'}. Export again."
        )
    sized, sized_from, sized_to = read_sizing(sizing)
    sized_from = since or sized_from
    progress(f"Read {result.rows} rows ({len(items)} reservation items), {len(ai_records)} assistant records, "
             f"{len(sized)} sized items.")

    # One assessment per reservation item, shared by its rows.
    judged: dict[Key, tuple[str, str, Decimal | None, Decimal | None]] = {}
    shared: dict[str, str] = {}
    for key, item in items.items():
        if item.is_ai:
            a = assess.assess_ai(ai_records.get(item.session_id or ""), sap_reserved=item.reserved)
        elif key in sized and not assess.excluded(item.material, prefixes):
            a = assess.assess_non_ai(sized[key], reserved=item.reserved, issued=item.issued)
        else:
            a = assess.why_not_sized(
                material=item.material, created_on=item.created_on, prefixes=prefixes,
                sized_from=sized_from, sized_to=sized_to,
            )
        text = json.dumps(a.to_json(), separators=(",", ":"))
        text = shared.setdefault(text, text) if a.verdict_class == assess.NOT_JUDGED else text
        judged[key] = (a.verdict_class, text, a.saving_units, a.saving_value)
        result.classes[a.verdict_class] += 1
        if a.verdict_class == assess.DISAGREE:
            result.non_ai_with_saving += 1
            result.non_ai_saving += a.saving_value or 0
        elif a.verdict_class == assess.AI_SAVED:
            result.ai_with_saving += 1
            result.ai_saving += a.saving_value or 0
    result.items = len(items)

    run = Run(
        status="loading", source=str(meta.get("source") or "prod"), exported_at=_when(meta.get("exported_at")),
        snapshot_version=meta.get("snapshot_version"), sap_as_of=_day(meta.get("sap_as_of")),
        snapshot_built_at=_when(meta.get("snapshot_built_at")), ledger_file=ledger.name[:200],
        sizing_file=sizing.name[:200] if sizing else None, sized_from=sized_from, sized_to=sized_to,
        excluded=",".join(prefixes)[:200], rows=0,
    )
    db.add(run)
    db.commit()
    result.run_id = run.id

    seen: set[Key] = set()
    batch: list[dict] = []
    written = 0
    for line in read_lines(ledger):
        if line.get("kind") != "row":
            continue
        row = line["row"]
        key = _key(row)
        cls, text, units, value = judged[key]
        batch.append(
            {
                "run_id": run.id, "seq": int(line["seq"]), "reservation_number": key[0], "reservation_item": key[1],
                "material": str(row.get("material") or ""), "plant": str(row.get("plant") or ""),
                "pr_number": row.get("pr_number"), "lifecycle_status": str(row.get("lifecycle_status") or ""),
                "created_on": _day(row.get("created_date")), "is_ai": bool(row.get("session_id")),
                "session_id": row.get("session_id"), "verdict_class": cls, "first_of_item": key not in seen,
                "saving_units": units, "saving_value": value,
                "payload": json.dumps(row, separators=(",", ":")), "assessment": text,
            }
        )
        seen.add(key)
        if len(batch) >= BATCH:
            db.execute(insert(Row), batch)
            db.commit()
            written += len(batch)
            batch = []
            if written % 20_000 == 0:
                progress(f"  {written}/{result.rows} rows in")
    if batch:
        db.execute(insert(Row), batch)
        written += len(batch)
    db.execute(update(Run).where(Run.id == run.id).values(status="ready", rows=written))
    db.commit()
    for (old,) in db.execute(select(Run.id).where(Run.id != run.id)).all():
        db.execute(delete(Row).where(Row.run_id == old))
        db.execute(delete(Run).where(Run.id == old))
        db.commit()
    return result


def clear(db: Session) -> int:
    n = db.execute(delete(Row)).rowcount or 0
    db.execute(delete(Run))
    db.commit()
    return n


# --- reads -----------------------------------------------------------------------


def current_run(db: Session, source: str) -> Run | None:
    return db.execute(
        select(Run).where(Run.status == "ready", Run.source == source).order_by(Run.id.desc()).limit(1)
    ).scalar_one_or_none()


@dataclass(frozen=True)
class Filters:
    material: str | None = None
    plant: str | None = None
    reservation_number: str | None = None
    pr_number: str | None = None
    statuses: frozenset[str] | None = None
    session_id: str | None = None
    ai: bool | None = None
    created_from: date | None = None
    created_to: date | None = None
    verdict: str | None = None


def _variants(value: str) -> list[str]:
    value = value.strip()
    bare = value.lstrip("0")
    return [value] if not bare or bare == value else [value, bare]


def _where(run: Run, f: Filters) -> list:
    clauses = [Row.run_id == run.id]
    if f.material:
        clauses.append(Row.material.in_(_variants(f.material)))
    if f.plant:
        clauses.append(Row.plant == f.plant.strip())
    if f.reservation_number:
        clauses.append(Row.reservation_number.in_(_variants(f.reservation_number)))
    if f.pr_number:
        clauses.append(Row.pr_number.in_(_variants(f.pr_number)))
    if f.statuses is not None:
        clauses.append(Row.lifecycle_status.in_(sorted(f.statuses)))
    if f.session_id:
        clauses.append(Row.session_id == f.session_id.strip().upper())
    if f.ai is not None:
        # Never .is_(True): SQL Server refuses "IS 1".
        clauses.append(Row.is_ai == f.ai)
    if f.created_from is not None:
        clauses.append(Row.created_on >= f.created_from)
    if f.created_to is not None:
        clauses.append(Row.created_on <= f.created_to)
    if f.verdict:
        clauses.append(Row.verdict_class.in_(FILTERS[f.verdict]))
    return clauses


# Added here, never exported: not "missing" from an export.
_SERVED_HERE = frozenset({"source_environment", "assessment", "unavailable_fields"})


def to_response(row: Row, source: str) -> ReservationLedgerEntryResponse:
    data = json.loads(row.payload)
    # A field the export has no key for at all came from code older than this
    # schema (prod behind dev); a key with null is SAP's own blank.
    data["unavailable_fields"] = sorted(
        name for name in ReservationLedgerEntryResponse.model_fields if name not in data and name not in _SERVED_HERE
    )
    data["assessment"] = json.loads(row.assessment)
    data["source_environment"] = source
    return ReservationLedgerEntryResponse.model_validate(data)


def list_rows(db: Session, run: Run, f: Filters, *, limit: int, offset: int) -> tuple[list[ReservationLedgerEntryResponse], int]:
    clauses = _where(run, f)
    total = db.scalar(select(func.count()).select_from(Row).where(*clauses)) or 0
    rows = db.scalars(select(Row).where(*clauses).order_by(Row.seq).limit(limit).offset(offset)).all()
    return [to_response(r, run.source) for r in rows], total


def one(db: Session, run: Run, reservation_number: str, reservation_item: str) -> ReservationLedgerEntryResponse | None:
    row = db.scalars(
        select(Row)
        .where(Row.run_id == run.id, Row.reservation_number.in_(_variants(reservation_number)),
               Row.reservation_item == reservation_item.strip())
        .order_by(Row.seq)
        .limit(1)
    ).first()
    return to_response(row, run.source) if row is not None else None


def summary(db: Session, run: Run, f: Filters) -> dict:
    """The cards over every row the filters keep. Reservation items are
    counted once (``first_of_item``): a split PO line repeats its item."""
    clauses = _where(run, f)
    rows = db.scalar(select(func.count()).select_from(Row).where(*clauses)) or 0
    # "== True", never .is_(True): SQL Server refuses "IS 1".
    items = [*clauses, Row.first_of_item == True]
    by_class = dict(
        db.execute(select(Row.verdict_class, func.count()).where(*items).group_by(Row.verdict_class)).all()
    )

    def saving(cls: str) -> tuple[int, Decimal, int]:
        n, value = db.execute(
            select(func.count(), func.sum(Row.saving_value)).where(*items, Row.verdict_class == cls)
        ).one()
        unpriced = db.scalar(
            select(func.count()).select_from(Row).where(*items, Row.verdict_class == cls, Row.saving_value.is_(None))
        ) or 0
        return n or 0, value or Decimal(0), unpriced

    non_ai_n, non_ai_value, non_ai_unpriced = saving(assess.DISAGREE)
    ai_n, ai_value, ai_unpriced = saving(assess.AI_SAVED)
    counts = {name: sum(by_class.get(c, 0) for c in classes) for name, classes in FILTERS.items()}
    return {
        "source": run.source,
        "exported_at": run.exported_at,
        "sap_as_of": run.sap_as_of,
        "snapshot_built_at": run.snapshot_built_at,
        "snapshot_version": run.snapshot_version,
        "loaded_at": run.loaded_at,
        "sized_from": run.sized_from,
        "sized_to": run.sized_to,
        "rows": rows,
        "non_ai_items": sum(by_class.get(c, 0) for c in assess.NON_AI_CLASSES),
        "non_ai_with_saving": non_ai_n,
        "non_ai_saving_value": non_ai_value,
        "non_ai_unpriced": non_ai_unpriced,
        "ai_items": sum(by_class.get(c, 0) for c in assess.AI_CLASSES),
        "ai_with_saving": ai_n,
        "ai_saving_value": ai_value,
        "ai_unpriced": ai_unpriced,
        "filter_counts": counts,
    }
