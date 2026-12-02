"""Rows SAP no longer returns: tracked, confirmed, verified, archived, deleted.

WHY

Every SAP read reaches ``raw_<table>`` through a merge that updates and
inserts and never deletes. A row SAP removes outright -- no deletion flag, no
change document, simply gone; 16 requisition items on PRD by 30 Nov 2026 --
therefore stays in our table for ever, and the pages go on showing it as an
open requisition.

The open-documents re-read (``app.ingest.open_docs``) asks SAP for every open
document by key three times a day and already sees which of our rows did not
come back (``sync_rows.missing_in_sap``). This module decides what to do with
them -- carefully, because a missing row can also mean SAP answered badly.

HOW (per set, after its open documents were read and merged)

1. Rows SAP returned are taken off the list (``returned``), whatever they were.
2. Each of our rows SAP did not return is tracked in ``sap_removed_row`` and
   counted (``missing``). Nothing is changed in raw_<table>.
3. A row is CONFIRMED once missed by ``SAP_REMOVED_MIN_MISSES`` clean reads,
   the first and the latest ``SAP_REMOVED_MIN_HOURS`` apart. A read is clean
   only when the fetch and the merge succeeded and SAP returned rows at all.
4. A confirmed row is deleted only when every guard passes; otherwise it is
   ``held`` and the note says which guard:
     - the brake: no more than ``SAP_REMOVED_MAX_ROWS`` rows of the set, and
       no more than ``SAP_REMOVED_MAX_SHARE`` of the rows read, missing at once;
     - still OPEN on our side (the open-documents rule for the row itself) and
       created within ``SAP_REMOVED_MAX_AGE_MONTHS`` -- SAP archives old,
       closed documents, which is not a deletion and must not become one here;
     - not named by an I8 repair attestation (requisitions);
     - a fresh read of its document from SAP, right before the delete, still
       does not return it, while a control document from the same read does.
5. Deleted: the whole raw row is copied into ``sap_removed_row.row_json`` and
   removed from raw_<table> in ONE transaction, by its exact stored key, with
   the row count checked (any surprise rolls everything back). Then an
   ``ingestion_run`` row is written, so the I13 snapshot and the I08 register
   rebuild from the table without it, exactly as after a delta.

Nothing is deleted unless SAP_REMOVED_APPLY is on AND the caller holds the
delta's lock (the scheduler's run; ``python -m app.ingest --open-docs`` never
deletes). With APPLY off the log says what WOULD be deleted. A deleted row SAP
returns again is put back by the merge itself and marked ``returned``; one can
be put back by hand with ``python -m app.ingest --sap-removed-restore ID``,
after which it is ``kept`` and never deleted again.

Sets without a rule in ``REMOVAL_RULES`` are never touched: requisitions only,
for now. Reservations and purchase orders carry state in the initiatives
(I13 exceptions, I8 lines) that has to be closed first.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable

from app.core.config import get_settings
from app.core.logging import get_logger
from app.ingest.manifest import IngestSpec

logger = get_logger(__name__)

# The ingestion_run source for a delete or a restore.
SOURCE = "sap-removed"

# Identities named in one log line, at most.
LOG_LIMIT = 20

# The share brake (SAP_REMOVED_MAX_SHARE) counts only above this many missing
# rows: one row missing of three read is not a sign that SAP answered badly.
BRAKE_SHARE_FLOOR = 5


# --- What makes a row safe to delete, per set ------------------------------------


def _blank(value: Any) -> bool:
    return value is None or str(value).strip() == ""


def _no_document(value: Any) -> bool:
    """Blank, or SAP's all-zero 'none' ('0000000000')."""
    return _blank(value) or str(value).strip().strip("0") == ""


def _requisition_open(row: dict[str, Any]) -> bool:
    """``refresh.OPEN_ROWS["PurchaseRequisitionSet"]`` for one row: not
    deleted, not closed, not yet on a purchase order."""
    return _blank(row.get("LOEKZ")) and _blank(row.get("EBAKZ")) and _no_document(row.get("EBELN"))


@dataclass(frozen=True)
class RemovalRule:
    """When one of a set's rows may go, once SAP has stopped returning it.

    ``is_open`` reads the raw row by upper-cased column name. ``date_column``
    is the row's creation date (the age guard). ``plant_column`` picks a
    control document from the same plant. ``attestation_type`` names the I8
    attestations that may point at the document (``i8_attestation``)."""

    is_open: Callable[[dict[str, Any]], bool]
    date_column: str
    plant_column: str | None = None
    attestation_type: str | None = None


REMOVAL_RULES: dict[str, RemovalRule] = {
    "PurchaseRequisitionSet": RemovalRule(
        is_open=_requisition_open, date_column="BADAT", plant_column="WERKS", attestation_type="PR",
    ),
}


def parse_sap_date(value: Any) -> date | None:
    """A date as the views read one (``refresh._as_date``: styles 104, 112 and
    23 -- '24.11.2026', '20261124', '2026-11-24'). None for blank, SAP's
    '00000000' or anything else."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.strip("0") == "":
        return None
    for fmt, piece in (("%d.%m.%Y", text), ("%Y%m%d", text), ("%Y-%m-%d", text[:10])):
        try:
            return datetime.strptime(piece, fmt).date()
        except ValueError:
            continue
    return None


# --- The outcome ----------------------------------------------------------------------


@dataclass
class RemovedOutcome:
    """One set's pass, for the open-documents summary and the log."""

    missing: int = 0            # our rows SAP did not return in this read
    new: int = 0                # of those, first missed in this read
    returned: int = 0           # tracked rows SAP returned again
    confirmed: int = 0          # missed often and long enough
    deleted: int = 0
    would_delete: int = 0       # confirmed and past every guard, but no delete allowed here
    held: int = 0               # confirmed, kept by a guard
    brake: str | None = None
    deleted_sample: list[str] = field(default_factory=list)
    error: str | None = None


# --- Entry point ---------------------------------------------------------------------


def applies_to(name: str) -> bool:
    """Whether this pass runs for set ``name`` at all."""
    settings = get_settings()
    return bool(settings.sap_removed_enabled and name in settings.sap_removed_set_list and name in REMOVAL_RULES)


def process(
    spec: IngestSpec,
    shape,
    document_prop: str,
    keys: list[str],
    sap_rows: list[dict[str, Any]],
    db_rows: list[dict[str, Any]],
    *,
    engine,
    allow_delete: bool = False,
    now: datetime | None = None,
    verify: Callable[[IngestSpec, str, list[str]], list[dict[str, Any]]] | None = None,
) -> RemovedOutcome | None:
    """Track, confirm and -- when ``allow_delete`` -- delete the rows of
    ``db_rows`` (our rows for the open documents ``keys``) that ``sap_rows``
    (SAP's answer for the same documents) lacks. None when the pass is off for
    this set. Never raises: a failure is the outcome's ``error``, and a
    failure before the delete transaction commits changes nothing in
    raw_<table>."""
    if not applies_to(spec.name):
        return None
    outcome = RemovedOutcome()
    try:
        _process(spec, shape, document_prop, keys, sap_rows, db_rows, outcome, engine=engine,
                 allow_delete=allow_delete, now=now or datetime.now(timezone.utc), verify=verify or _read_documents)
    except Exception as exc:
        outcome.error = str(exc) or type(exc).__name__
        logger.warning("%s: rows SAP no longer returns were not processed -- %s", spec.name, outcome.error)
    return outcome


# --- The pass ------------------------------------------------------------------------


def _identity(values: tuple[str, ...]) -> str:
    return "/".join(values)


def _aware(moment: datetime | None) -> datetime | None:
    """A stored timestamp in UTC; SQLite hands back naive ones."""
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _upper(row: dict[str, Any]) -> dict[str, Any]:
    return {str(k).upper(): v for k, v in row.items()}


def _process(spec, shape, document_prop, keys, sap_rows, db_rows, outcome: RemovedOutcome, *,
             engine, allow_delete: bool, now: datetime, verify) -> None:
    from sqlalchemy import inspect

    from app.ingest import sync_rows
    from app.models.sap_removed_row import SapRemovedRow

    if not inspect(engine).has_table(SapRemovedRow.__tablename__):
        raise RuntimeError("table sap_removed_row does not exist yet (alembic upgrade head)")
    if not keys:
        return
    if not sap_rows:
        # SAP answered nothing for every open document: a failure far likelier
        # than a mass deletion. Not counted as a miss.
        raise RuntimeError(f"SAP returned no rows for {len(keys):,} open document(s); not counted as a read")

    rule = REMOVAL_RULES[spec.name]
    settings = get_settings()
    doc_column = shape.column_for(document_prop)
    if doc_column is None:
        raise RuntimeError(f"{shape.table} has no column for {document_prop}")

    returned = {_identity(sync_rows.identity_of_sap_row(r, shape)) for r in sap_rows}
    ours: dict[str, dict[str, Any]] = {}
    for row in db_rows:
        ours.setdefault(_identity(sync_rows.identity_of_db_row(row, shape)), row)
    missing = {identity: row for identity, row in ours.items() if identity not in returned}
    outcome.missing = len(missing)

    tracked = _load_tracked(engine, shape.table)
    _track(engine, spec, shape, document_prop, doc_column, tracked, returned, missing, outcome, now)
    tracked = _load_tracked(engine, shape.table)

    min_hours = max(settings.sap_removed_min_hours, 0)
    confirmed = [
        t for identity, t in tracked.items()
        if identity in missing and t["status"] in ("missing", "held")
        and t["miss_count"] >= max(settings.sap_removed_min_misses, 1)
        and (_aware(t["last_missing_at"]) - _aware(t["first_missing_at"])).total_seconds() >= min_hours * 3600
    ]
    outcome.confirmed = len(confirmed)
    if not confirmed:
        return

    # The brake, over everything missing in this read -- not only the newly
    # missing, or a SAP outage that hid 2,000 rows would pass it on the
    # second read.
    limit_share = max(settings.sap_removed_max_share * len(ours), BRAKE_SHARE_FLOOR)
    if outcome.missing > settings.sap_removed_max_rows or outcome.missing > limit_share:
        outcome.brake = (
            f"{outcome.missing:,} of {len(ours):,} row(s) missing at once, above the brake "
            f"({settings.sap_removed_max_rows:,} rows / {settings.sap_removed_max_share:.0%})"
        )
        _hold(engine, confirmed, f"brake: {outcome.brake}", outcome)
        logger.error("%s: nothing deleted -- %s. Check SAP before raising the brake.", spec.name, outcome.brake)
        return

    # The row-level guards, on the full rows as they are now.
    with engine.connect() as connection:
        full = _full_rows(connection, shape, doc_column, spec, document_prop, [t["document_key"] for t in confirmed])
    attested = _attested_documents(engine, rule) if rule.attestation_type else set()
    cutoff = _months_back(now.date(), max(settings.sap_removed_max_age_months, 1))
    eligible: list[dict[str, Any]] = []
    for t in confirmed:
        reason = _guard(rule, t, full.get(t["row_key"], []), attested, cutoff)
        if reason:
            _hold(engine, [t], reason, outcome)
        else:
            eligible.append(t)
    if not eligible:
        return

    if not allow_delete:
        outcome.would_delete = len(eligible)
        why = "SAP_REMOVED_APPLY is off" if not settings.sap_removed_apply else "not the scheduler's run"
        _note(engine, eligible, f"confirmed; would be deleted ({why})")
        logger.warning(
            "%s: %d row(s) confirmed gone from SAP and would be deleted from %s (%s) -- %s",
            spec.name, len(eligible), shape.table, why,
            ", ".join(t["row_key"] for t in eligible[:LOG_LIMIT]),
        )
        return

    # A fresh read of each document, with a control the same read returned.
    plants = {
        str(_upper(row).get(rule.plant_column)).strip()
        for t in eligible for row in full.get(t["row_key"], [])
        if rule.plant_column and not _blank(_upper(row).get(rule.plant_column))
    }
    eligible = _verify(spec, shape, document_prop, rule, eligible, sap_rows, plants, verify, engine, outcome)
    if not eligible:
        return

    _delete(engine, spec, shape, doc_column, document_prop, rule, eligible, cutoff, now, outcome)
    if outcome.deleted:
        from app.ingest.raw_merge import _record_merge

        _record_merge(engine, shape.table, f"{SOURCE}:{spec.name}")
        logger.warning(
            "%s: %d row(s) SAP deleted are now removed from %s too (archived in sap_removed_row) -- %s",
            spec.name, outcome.deleted, shape.table, ", ".join(outcome.deleted_sample),
        )


# --- Tracking -------------------------------------------------------------------------


_TRACKED_COLUMNS = ("id", "row_key", "document_key", "status", "miss_count", "first_missing_at", "last_missing_at")


def _load_tracked(engine, table: str) -> dict[str, dict[str, Any]]:
    """Every tracking row of ``table`` by identity (a few dozen at most)."""
    from sqlalchemy import select

    from app.models.sap_removed_row import SapRemovedRow

    t = SapRemovedRow.__table__
    with engine.connect() as connection:
        rows = connection.execute(
            select(*(t.c[c] for c in _TRACKED_COLUMNS)).where(t.c.raw_table == table)
        ).fetchall()
    return {r.row_key: dict(zip(_TRACKED_COLUMNS, r)) for r in rows}


def _track(engine, spec, shape, document_prop, doc_column, tracked, returned, missing, outcome, now) -> None:
    """Rows SAP returned leave the list; rows it did not are counted. One transaction."""
    from sqlalchemy import update

    from app.ingest.refresh import pad_key
    from app.models.sap_removed_row import SapRemovedRow

    t = SapRemovedRow.__table__
    with engine.begin() as connection:
        for identity, row in tracked.items():
            if identity in returned and row["status"] in ("missing", "held", "deleted"):
                note = (
                    "SAP returned it after it was deleted here; the merge put it back"
                    if row["status"] == "deleted" else "SAP returned it again"
                )
                connection.execute(update(t).where(t.c.id == row["id"]).values(
                    status="returned", returned_at=now, note=note))
                outcome.returned += 1
                level = logger.warning if row["status"] == "deleted" else logger.info
                level("%s: %s %s", spec.name, identity, note)

        for identity, row in missing.items():
            known = tracked.get(identity)
            if known is None:
                key_values = {c: row.get(c) for c in shape.identity_columns}
                connection.execute(t.insert().values(
                    entity_set=spec.name, raw_table=shape.table, row_key=identity[:200],
                    document_key=str(pad_key(row.get(doc_column), spec, document_prop)).strip()[:64],
                    key_values=json.dumps(key_values, default=str), status="missing", miss_count=1,
                    first_missing_at=now, last_missing_at=now,
                ))
                outcome.new += 1
            elif known["status"] in ("returned", "deleted"):
                # Gone again (or back in our table after a delete): the clock restarts.
                connection.execute(update(t).where(t.c.id == known["id"]).values(
                    status="missing", miss_count=1, first_missing_at=now, last_missing_at=now,
                    note="missing again"))
                outcome.new += 1
            else:  # missing, held, kept: one more miss
                connection.execute(update(t).where(t.c.id == known["id"]).values(
                    miss_count=t.c.miss_count + 1, last_missing_at=now))


def _hold(engine, rows: list[dict[str, Any]], note: str, outcome: RemovedOutcome) -> None:
    from sqlalchemy import update

    from app.models.sap_removed_row import SapRemovedRow

    t = SapRemovedRow.__table__
    with engine.begin() as connection:
        for row in rows:
            connection.execute(update(t).where(t.c.id == row["id"]).values(status="held", note=note[:500]))
    outcome.held += len(rows)


def _note(engine, rows: list[dict[str, Any]], note: str) -> None:
    from sqlalchemy import update

    from app.models.sap_removed_row import SapRemovedRow

    t = SapRemovedRow.__table__
    with engine.begin() as connection:
        for row in rows:
            connection.execute(update(t).where(t.c.id == row["id"]).values(status="missing", note=note[:500]))


# --- Guards ---------------------------------------------------------------------------


def _months_back(today: date, months: int) -> date:
    from app.ingest.open_docs import _months_back as months_back

    return months_back(today, months)


def _full_rows(connection, shape, doc_column, spec, document_prop, documents) -> dict[str, list[dict[str, Any]]]:
    """Every raw row of ``documents`` (each document in every stored
    spelling), whole, grouped by identity."""
    from sqlalchemy import text

    from app.ingest import sync_rows
    from app.seed.sqlserver import quote

    variants = sync_rows.key_variants(documents, spec, document_prop)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for start in range(0, len(variants), sync_rows.DB_KEY_BATCH):
        chunk = variants[start : start + sync_rows.DB_KEY_BATCH]
        names = [f"k{i}" for i in range(len(chunk))]
        result = connection.execute(
            text(f"SELECT * FROM {quote(shape.table)} WHERE {quote(doc_column)} IN ({', '.join(':' + n for n in names)})"),
            dict(zip(names, chunk)),
        )
        columns = list(result.keys())
        for raw in result:
            row = dict(zip(columns, raw))
            grouped.setdefault(_identity(sync_rows.identity_of_db_row(row, shape)), []).append(row)
    return grouped


def _guard(rule: RemovalRule, tracked: dict[str, Any], rows: list[dict[str, Any]], attested: set[str], cutoff: date) -> str | None:
    """Why this row may not be deleted, or None."""
    from app.ingest.sync_rows import norm_key

    if not rows:
        return "no longer in the raw table; nothing to delete"
    for row in rows:
        upper = _upper(row)
        if not rule.is_open(upper):
            return "closed on our side (deleted, completed or on a purchase order): SAP may have archived it"
        created = parse_sap_date(upper.get(rule.date_column))
        if created is None:
            return f"no readable {rule.date_column}; cannot tell its age"
        if created < cutoff:
            return f"{rule.date_column} {created.isoformat()} is older than {cutoff.isoformat()}: SAP may have archived it"
    if norm_key(tracked["document_key"]) in attested:
        return "named by an I8 repair attestation"
    return None


def _attested_documents(engine, rule: RemovalRule) -> set[str]:
    """Documents an I8 attestation names, keys compared without padding.
    Raises when the table exists and cannot be read: no delete on a guess."""
    from sqlalchemy import inspect, text

    from app.ingest.sync_rows import norm_key

    if not inspect(engine).has_table("i8_attestation"):
        return set()
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT repair_document FROM i8_attestation WHERE repair_document_type = :t "
                 "AND repair_document IS NOT NULL"),
            {"t": rule.attestation_type},
        ).fetchall()
    return {norm_key(r[0]) for r in rows}


# --- The verification read --------------------------------------------------------------


def _read_documents(spec: IngestSpec, document_prop: str, documents: list[str]) -> list[dict[str, Any]]:
    """Every row SAP has now for ``documents``, by key -- the read the
    open-documents fetch makes. Raises when the read is incomplete."""
    from app.ingest.fetch import _read_keys
    from app.integrations.sap.client import SapClient

    read = _read_keys(SapClient(), spec, documents, key_property=document_prop)
    shortfall = read.shortfall()
    if shortfall:
        raise RuntimeError(shortfall)
    if read.duplicate_keys:
        raise RuntimeError(f"{read.duplicate_keys} duplicate row(s) in the answer")
    return list(read.rows)


def _control_document(sap_rows, rule: RemovalRule, shape, document_prop, plants: set[str]) -> str | None:
    """A document SAP returned in this read, from one of ``plants`` when it can."""
    plant_prop = next((p for p, c in shape.columns.items() if rule.plant_column and c.upper() == rule.plant_column), None)
    fallback = None
    for row in sap_rows:
        document = row.get(document_prop)
        if _blank(document):
            continue
        if plant_prop is None or not plants or str(row.get(plant_prop) or "").strip() in plants:
            return str(document).strip()
        fallback = fallback or str(document).strip()
    return fallback


def _verify(spec, shape, document_prop, rule, eligible, sap_rows, plants, verify, engine, outcome) -> list[dict[str, Any]]:
    """The rows a fresh read still does not return. Holds them all when the
    read fails or the control comes back empty."""
    from app.ingest import sync_rows

    control = _control_document(sap_rows, rule, shape, document_prop, plants)
    if control is None:
        _hold(engine, eligible, "verification read: no control document in this read", outcome)
        return []
    # The control may be a candidate's own document (another item of it SAP
    # still returns) -- a fine control; asked for once.
    documents: dict[str, str] = {}
    for key in [t["document_key"] for t in eligible] + [control]:
        documents.setdefault(sync_rows.norm_key(key), key)
    try:
        rows = verify(spec, document_prop, sorted(documents.values()))
    except Exception as exc:
        _hold(engine, eligible, f"verification read failed: {exc}", outcome)
        logger.warning("%s: verification read failed, nothing deleted -- %s", spec.name, exc)
        return []

    by_document = {sync_rows.norm_key(r.get(document_prop)) for r in rows}
    if sync_rows.norm_key(control) not in by_document:
        _hold(engine, eligible, f"verification read: control document {control} came back empty", outcome)
        logger.warning("%s: control document %s came back empty, nothing deleted", spec.name, control)
        return []

    present = {_identity(sync_rows.identity_of_sap_row(r, shape)) for r in rows}
    still_gone = []
    for t in eligible:
        if t["row_key"] in present:
            # SAP has it after all; the next re-read merges it and marks it returned.
            _hold(engine, [t], "verification read returned it; not deleted", outcome)
        else:
            still_gone.append(t)
    return still_gone


# --- Archive and delete ----------------------------------------------------------------


def _delete(engine, spec, shape, doc_column, document_prop, rule, eligible, cutoff, now, outcome) -> None:
    """Archive and delete, one transaction. Every row is re-read and
    re-checked inside it; any row count that is not exactly what was read
    rolls the whole transaction back."""
    from sqlalchemy import text, update

    from app.models.sap_removed_row import SapRemovedRow
    from app.seed.sqlserver import quote

    t = SapRemovedRow.__table__
    deleted: list[str] = []
    held: list[tuple[dict[str, Any], str]] = []
    with engine.begin() as connection:
        grouped = _full_rows(connection, shape, doc_column, spec, document_prop,
                             [e["document_key"] for e in eligible])
        for tracked in eligible:
            physical = grouped.get(tracked["row_key"], [])
            reason = _guard(rule, tracked, physical, set(), cutoff)
            if reason:
                held.append((tracked, reason))
                continue
            # By the exact stored key values; each distinct spelling once.
            spellings: dict[tuple, int] = {}
            for row in physical:
                values = tuple(row.get(c) for c in shape.identity_columns)
                spellings[values] = spellings.get(values, 0) + 1
            for values, expected in spellings.items():
                clauses, params = [], {}
                for i, (column, value) in enumerate(zip(shape.identity_columns, values)):
                    if value is None:
                        clauses.append(f"{quote(column)} IS NULL")
                    else:
                        clauses.append(f"{quote(column)} = :v{i}")
                        params[f"v{i}"] = value
                result = connection.execute(
                    text(f"DELETE FROM {quote(shape.table)} WHERE {' AND '.join(clauses)}"), params
                )
                if result.rowcount != expected:
                    raise RuntimeError(
                        f"{tracked['row_key']}: deleting {expected} row(s) touched {result.rowcount}; "
                        "rolled back, nothing deleted"
                    )
            connection.execute(update(t).where(t.c.id == tracked["id"]).values(
                status="deleted", deleted_at=now, row_json=json.dumps(physical, default=str),
                note=f"deleted: missed {tracked['miss_count']} reads since "
                     f"{_aware(tracked['first_missing_at']).isoformat(timespec='minutes')}, verified gone"))
            deleted.append(tracked["row_key"])
    outcome.deleted = len(deleted)
    outcome.deleted_sample = deleted[:LOG_LIMIT]
    for tracked, reason in held:
        _hold(engine, [tracked], reason, outcome)


# --- By hand: list and restore ----------------------------------------------------------


def tracked(engine=None, *, status: str | None = None) -> list[dict[str, Any]]:
    """Every tracking row (or those with ``status``), newest first."""
    from sqlalchemy import select

    from app.core.db import get_engine
    from app.models.sap_removed_row import SapRemovedRow

    engine = engine or get_engine()
    t = SapRemovedRow.__table__
    query = select(t).order_by(t.c.last_missing_at.desc(), t.c.id.desc())
    if status:
        query = query.where(t.c.status == status)
    with engine.connect() as connection:
        return [dict(r._mapping) for r in connection.execute(query)]


def restore(row_id: int, engine=None, *, now: datetime | None = None) -> str:
    """Put a deleted row back into its raw table, whole, as it was archived,
    and mark it ``kept`` so the job never deletes it again. A row already back
    in the table (by the same stored key) is not inserted twice. Returns what
    was done; raises when there is nothing to restore. The caller holds the
    delta's lock."""
    from sqlalchemy import inspect, select, text, update

    from app.core.db import get_engine
    from app.models.sap_removed_row import SapRemovedRow
    from app.seed.sqlserver import quote

    engine = engine or get_engine()
    now = now or datetime.now(timezone.utc)
    t = SapRemovedRow.__table__
    with engine.connect() as connection:
        found = connection.execute(select(t).where(t.c.id == row_id)).first()
    if found is None:
        raise LookupError(f"no sap_removed_row with id {row_id}")
    row = dict(found._mapping)
    if row["status"] != "deleted" or not row["row_json"]:
        raise ValueError(f"{row['row_key']} is '{row['status']}', not deleted: nothing to restore")

    archived: list[dict[str, Any]] = json.loads(row["row_json"])
    key_columns = list(json.loads(row["key_values"]))
    present = {c["name"] for c in inspect(engine).get_columns(row["raw_table"])}
    inserted = skipped = 0
    dropped: set[str] = set()
    with engine.begin() as connection:
        for values in archived:
            clauses, params = [], {}
            for i, column in enumerate(key_columns):
                if values.get(column) is None:
                    clauses.append(f"{quote(column)} IS NULL")
                else:
                    clauses.append(f"{quote(column)} = :k{i}")
                    params[f"k{i}"] = values.get(column)
            exists = connection.execute(
                text(f"SELECT COUNT(*) FROM {quote(row['raw_table'])} WHERE {' AND '.join(clauses)}"), params
            ).scalar()
            if exists:
                skipped += 1
                continue
            columns = [c for c in values if c in present]
            dropped |= {c for c in values if c not in present}
            connection.execute(
                text(f"INSERT INTO {quote(row['raw_table'])} ({', '.join(quote(c) for c in columns)}) "
                     f"VALUES ({', '.join(f':c{i}' for i in range(len(columns)))})"),
                {f"c{i}": values[c] for i, c in enumerate(columns)},
            )
            inserted += 1
        connection.execute(update(t).where(t.c.id == row_id).values(
            status="kept", restored_at=now,
            note=f"restored by hand ({inserted} inserted, {skipped} already there); never deleted again"))

    if inserted:
        from app.ingest.raw_merge import _record_merge

        _record_merge(engine, row["raw_table"], f"{SOURCE}-restore:{row['entity_set']}")
    message = f"{row['raw_table']} {row['row_key']}: {inserted} row(s) restored, {skipped} already there; now kept"
    if dropped:
        message += f" (column(s) no longer in the table, not restored: {', '.join(sorted(dropped))})"
    logger.warning("%s", message)
    return message
