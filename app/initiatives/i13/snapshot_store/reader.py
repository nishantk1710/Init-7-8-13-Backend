"""Read the I13 snapshot from Azure SQL, the way the routes read it from memory.

:class:`SqlSnapshot` is one ready version of the store. Its methods answer what
the routes used to compute by filtering the in-memory snapshot's tuples --
same filters, same order, same items -- but filter, count and page in SQL and
decode only the rows on the page. Each method returns ``(items, total)``,
``total`` being what the route reports in ``X-Total-Count``.

Plan-dependent results are the one thing not simply read back: the stored
legacy exception queue was computed with the generated reference plans only,
and :meth:`SqlSnapshot.exception_queue` re-evaluates just the material-plants
that captured plans touch, exactly as ``snapshot.exception_queue`` evaluates
the whole tenant with every plan.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import and_, case, false, func, not_, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.initiatives.i13.config import get_i13_config
from app.initiatives.i13.exceptions import exception_queue_from
from app.initiatives.i13.ledger_compat import (
    LegacyLedgerEntry,
    PoDetails,
    PrDetails,
    ProcurementStatus,
    document_numbers,
    legacy_ledger_id,
    matches_document,
)
from app.initiatives.i13.ordering import newest_created_first
from app.initiatives.i13.plan_vs_issued import PlanVsIssuedRow, from_payload
from app.initiatives.i13.models import (
    AgingBand,
    ConsumptionAttribution,
    ExceptionQueueItem,
    ExceptionType,
    MovementMetrics,
    PartialLedgerEntry,
    ProcurementChainDiagnostics,
    ReclassificationCandidate,
    ReservationLedgerEntry,
    WatchMetric,
)
from app.initiatives.i13.plans import (
    ConsumptionPlan,
    PlanSource,
    load_captured_plans,
    load_reference_plans,
)
from app.initiatives.i13.snapshot import GrniEntry, MonthlyConsumption
from app.initiatives.i13.snapshot_store import codec, kinds
from app.initiatives.i13.summary import I13Summary
from app.initiatives.i13.watch import OpenPoLine, open_po_lines, with_po_details
from app.models.i13_snapshot_store import I13SnapshotRecord, I13SnapshotRun
from app.shared.material_scope import MaterialScope
from app.shared.material_scope.vzi_internal import padded_forms

T = TypeVar("T")
Key = tuple[str, str]
R = I13SnapshotRecord


def _items(cls: type[T], payloads: Iterable[str]) -> list[T]:
    return [codec.decode(cls, json.loads(p)) for p in payloads]


@dataclass
class SqlSnapshot:
    """One ready version of the stored snapshot, read through ``db``."""

    db: Session
    run: I13SnapshotRun
    _meta: dict[str, Any] | None = field(default=None, repr=False)

    # --- what the run itself carries ---------------------------------------

    @property
    def version(self) -> int:
        return self.run.version

    @property
    def reference_date(self) -> date:
        return self.run.reference_date

    @property
    def built_at(self) -> datetime | None:
        return self.run.built_at

    @property
    def meta(self) -> dict[str, Any]:
        if self._meta is None:
            self._meta = json.loads(self.run.meta or "{}")
        return self._meta

    @property
    def history_months(self) -> tuple[str, ...]:
        return tuple(self.meta.get("history_months") or ())

    @property
    def recorded_history_start(self) -> date | None:
        """The earliest goods movement the build held, from its meta -- free,
        unlike ``movement_history_start()``, which scans the movement work
        table. None for a version built before this was recorded."""
        value = self.meta.get("movement_history_start")
        try:
            return date.fromisoformat(str(value)[:10]) if value else None
        except ValueError:
            return None

    @property
    def chain_diagnostics(self) -> ProcurementChainDiagnostics:
        d = dict(self.meta.get("chain_diagnostics") or {})
        d["duplicate_pr_keys"] = [tuple(k) for k in d.get("duplicate_pr_keys", [])]
        d["duplicate_po_keys"] = [tuple(k) for k in d.get("duplicate_po_keys", [])]
        return ProcurementChainDiagnostics(**d)

    @cached_property
    def reference_plans(self) -> list[ConsumptionPlan]:
        return load_reference_plans(Path(get_settings().i13_data_dir))

    # --- the query every list shares ---------------------------------------

    @staticmethod
    def _newest_first(column) -> list:
        """``column`` descending with NULLs last, on SQL Server and Postgres
        alike (neither takes the other's NULLS LAST spelling)."""
        return [case((column.is_(None), 1), else_=0), column.desc()]

    @staticmethod
    def _created_between(created_from: date | None, created_to: date | None) -> list:
        """The created-date range (``d2``), both ends inclusive. An item with
        no created date never matches a range."""
        clauses = []
        if created_from is not None:
            clauses.append(R.d2 >= created_from)
        if created_to is not None:
            clauses.append(R.d2 <= created_to)
        return clauses

    def has_created_dates(self, kind: str) -> bool:
        """Whether this version stored any created date (``d2``) for ``kind``:
        a version built before RECORD_LAYOUT 13 has none, so a created-date
        range over it would match nothing however wide it is."""
        row = self.db.execute(
            select(R.id).where(R.version == self.version, R.kind == kind, R.d2.is_not(None)).limit(1)
        ).first()
        return row is not None

    def _counts(self, clauses: list, column) -> dict[str, int]:
        """How many rows matching ``clauses`` hold each value of ``column`` --
        over every row, not a page of them."""
        rows = self.db.execute(
            select(column, func.count()).select_from(R).where(*clauses).group_by(column)
        ).all()
        return {value: n for value, n in rows if value is not None}

    def _where(
        self,
        kind: str,
        *,
        material: str | None = None,
        plant: str | None = None,
        oar_only: bool = False,
        f1: str | None = None,
        f2: str | None = None,
        f3: str | None = None,
        extra: Iterable = (),
    ) -> list:
        clauses = [R.version == self.version, R.kind == kind]
        if material:
            clauses.append(R.material == material)
        if plant:
            clauses.append(R.plant == plant)
        if oar_only:
            clauses.append(R.oar == True)
        if f1 is not None:
            clauses.append(R.f1 == f1)
        if f2 is not None:
            clauses.append(R.f2 == f2)
        if f3 is not None:
            clauses.append(R.f3 == f3)
        clauses.extend(extra)
        return clauses

    def _page(self, clauses: list, order: list, limit: int | None, offset: int, columns=(R.payload,)):
        total = self.db.execute(select(func.count()).select_from(R).where(*clauses)).scalar_one()
        stmt = select(*columns).where(*clauses).order_by(*order).offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)
        return self.db.execute(stmt).all(), total

    def _list(self, cls: type[T], kind: str, *, order=None, limit=None, offset=0, **filters) -> tuple[list[T], int]:
        rows, total = self._page(self._where(kind, **filters), order or [R.seq], limit, offset)
        return _items(cls, (r.payload for r in rows)), total

    def _one(self, cls: type[T], kind: str, **filters) -> T | None:
        row = self.db.execute(select(R.payload).where(*self._where(kind, **filters)).limit(1)).first()
        return codec.decode(cls, json.loads(row.payload)) if row else None

    def _for_keys(self, cls: type[T], kind: str, keys: Iterable[Key]) -> list[T]:
        keys = list(dict.fromkeys(keys))
        if not keys:
            return []
        found: list[T] = []
        for start in range(0, len(keys), 200):
            chunk = keys[start : start + 200]
            match = or_(*(and_(R.material == m, R.plant == p) for m, p in chunk))
            rows = self.db.execute(
                select(R.payload).where(R.version == self.version, R.kind == kind, match).order_by(R.seq)
            ).scalars()
            found.extend(_items(cls, rows))
        return found

    # --- WATCH --------------------------------------------------------------

    def watch(
        self,
        *,
        plant=None,
        material=None,
        aging_band=None,
        grni: bool | None = None,
        acquired_vs_plan_status=None,
        oar_only=False,
        recent: bool = False,
        limit=None,
        offset=0,
    ) -> tuple[list[WatchMetric], int]:
        """``recent`` orders by last goods movement, newest first (a version
        built before that was stored falls back to material order)."""
        order = [*self._newest_first(R.d1), R.material, R.plant] if recent else [R.material, R.plant]
        return self._list(
            WatchMetric, kinds.WATCH,
            order=order, limit=limit, offset=offset,
            plant=plant, material=material, oar_only=oar_only,
            f1=aging_band.upper() if aging_band else None,
            f2=acquired_vs_plan_status.upper() if acquired_vs_plan_status else None,
            f3=None if grni is None else ("Y" if grni else "N"),
        )

    def watch_counts(
        self, *, plant=None, material=None, aging_band=None, grni: bool | None = None,
        acquired_vs_plan_status=None, oar_only=False,
    ) -> dict[str, Any]:
        """Totals for the dashboard's bars and tab badges, over every WATCH
        row the filters match -- not over a page of them."""
        clauses = self._where(
            kinds.WATCH, plant=plant, material=material, oar_only=oar_only,
            f1=aging_band.upper() if aging_band else None,
            f2=acquired_vs_plan_status.upper() if acquired_vs_plan_status else None,
            f3=None if grni is None else ("Y" if grni else "N"),
        )
        by_status = self._counts(clauses, R.f2)
        by_band = self._counts(clauses, R.f1)
        return {
            "total": sum(by_band.values()),
            "by_acquired_vs_plan_status": by_status,
            "by_aging_band": by_band,
        }

    def watch_row(self, material: str, plant: str) -> WatchMetric | None:
        return self._one(WatchMetric, kinds.WATCH, material=material, plant=plant)

    # --- movement metrics -------------------------------------------------------

    def movement_metrics(self, *, plant=None, material=None, aging_band=None, limit=None, offset=0):
        return self._list(
            MovementMetrics, kinds.MOVEMENT,
            order=[R.material, R.plant], limit=limit, offset=offset,
            plant=plant, material=material, f1=aging_band.upper() if aging_band else None,
        )

    # --- reclassification -------------------------------------------------------

    def reclassification(self, *, plant=None, material=None, candidates_only=False, limit=None, offset=0):
        return self._list(
            ReclassificationCandidate, kinds.RECLASS, limit=limit, offset=offset,
            plant=plant, material=material, f1="Y" if candidates_only else None,
        )

    # --- ledgers -------------------------------------------------------------------

    def _legacy_where(
        self, *, plant=None, material=None, oar_only=True,
        procurement_status=None, utilisation_status=None, delivery_status=None,
        has_reservation: bool | None = None, document_keys: set[str] | None = None,
        created_from: date | None = None, created_to: date | None = None,
        po_created_from: date | None = None, po_created_to: date | None = None,
    ) -> list:
        extra = self._created_between(created_from, created_to)
        # PO created at (EKKO-AEDAT), kept in n1 as yyyymmdd (RECORD_LAYOUT 15).
        if po_created_from is not None:
            extra.append(R.n1 >= kinds.date_number(po_created_from))
        if po_created_to is not None:
            extra.append(R.n1 <= kinds.date_number(po_created_to))
        # A line no reservation raised is NOT_TRACKED (ledger_compat.procurement_view).
        if has_reservation is True:
            extra.append(R.f2 != "NOT_TRACKED")
        elif has_reservation is False:
            extra.append(R.f2 == "NOT_TRACKED")
        if document_keys is not None:
            extra.append(R.rec_key.in_(sorted(document_keys)))
        return self._where(
            kinds.LLEDGER, plant=plant, material=material, oar_only=oar_only,
            f1=procurement_status.upper() if procurement_status else None,
            f2=utilisation_status.upper() if utilisation_status else None,
            f3=delivery_status.upper() if delivery_status else None,
            extra=extra,
        )

    def _document_keys(self, numbers: frozenset[str]) -> set[str]:
        """The ledger ids of the procurement lines whose PR or PO number is one
        of ``numbers``, found through the chain's indexed PR (f2) and PO (f3)."""
        rows = self.db.execute(
            select(R.payload).where(
                R.version == self.version, R.kind == kinds.CHAIN,
                or_(R.f2.in_(sorted(numbers)), R.f3.in_(sorted(numbers))),
            )
        ).scalars()
        return {legacy_ledger_id(e) for e in _items(PartialLedgerEntry, rows)}

    def _legacy_document_lines(self, numbers: frozenset[str], **filters) -> list[LegacyLedgerEntry]:
        """Every line a PR / PO search matches, newest first. Few enough to
        filter in Python: the ids narrow to that PR's or PO's lines, and the
        PO check drops another PO line of a PR item ordered across several."""
        keys = self._document_keys(numbers)
        if not keys:
            return []
        rows = self.db.execute(
            select(R.payload)
            .where(*self._legacy_where(document_keys=keys, **filters))
            .order_by(*self._newest_first(R.d1), R.seq)
        ).scalars()
        return [e for e in _items(LegacyLedgerEntry, rows) if matches_document(e, numbers)]

    def legacy_ledger(
        self, *, plant=None, material=None, oar_only=True,
        procurement_status=None, utilisation_status=None, delivery_status=None,
        has_reservation: bool | None = None, document: str | None = None,
        created_from: date | None = None, created_to: date | None = None,
        po_created_from: date | None = None, po_created_to: date | None = None,
        limit=None, offset=0,
    ):
        """Newest first: by PR date, else first goods receipt (kinds.lledger's
        ``d1``); lines with neither go last, in build order. ``document`` is a
        PR or PO number (:func:`document_numbers`)."""
        filters = dict(
            plant=plant, material=material, oar_only=oar_only, procurement_status=procurement_status,
            utilisation_status=utilisation_status, delivery_status=delivery_status,
            has_reservation=has_reservation, created_from=created_from, created_to=created_to,
            po_created_from=po_created_from, po_created_to=po_created_to,
        )
        numbers = document_numbers(document)
        if numbers:
            lines = self._legacy_document_lines(numbers, **filters)
            end = None if limit is None else offset + limit
            return lines[offset:end], len(lines)
        rows, total = self._page(
            self._legacy_where(**filters), [*self._newest_first(R.d1), R.seq], limit, offset,
        )
        return _items(LegacyLedgerEntry, (r.payload for r in rows)), total

    def legacy_ledger_counts(
        self, *, plant=None, material=None, oar_only=True,
        procurement_status=None, utilisation_status=None, delivery_status=None,
        has_reservation: bool | None = None, document: str | None = None,
        created_from: date | None = None, created_to: date | None = None,
        po_created_from: date | None = None, po_created_to: date | None = None,
    ) -> dict[str, Any]:
        """The procurement view's header: lines in total and by linkage status.
        The total is counted on its own, so a version built before linkage was
        stored beside the payload still reports it (with no breakdown)."""
        filters = dict(
            plant=plant, material=material, oar_only=oar_only, procurement_status=procurement_status,
            utilisation_status=utilisation_status, delivery_status=delivery_status,
            has_reservation=has_reservation, created_from=created_from, created_to=created_to,
            po_created_from=po_created_from, po_created_to=po_created_to,
        )
        numbers = document_numbers(document)
        if numbers:
            lines = self._legacy_document_lines(numbers, **filters)
            return {
                "total": len(lines),
                "by_linkage_status": dict(Counter(e.linkage_status.value for e in lines)),
            }
        clauses = self._legacy_where(**filters)
        total = self.db.execute(select(func.count()).select_from(R).where(*clauses)).scalar_one()
        return {"total": int(total), "by_linkage_status": self._counts(clauses, R.text1)}

    def legacy_entry(self, ledger_id: str, *, oar_only=True) -> LegacyLedgerEntry | None:
        return self._one(
            LegacyLedgerEntry, kinds.LLEDGER, oar_only=oar_only, extra=[R.rec_key == ledger_id]
        )

    def procurement_chain(
        self, *, material=None, plant=None, pr_number=None, po_number=None, lifecycle_status=None,
        limit=None, offset=0,
    ):
        return self._list(
            PartialLedgerEntry, kinds.CHAIN, limit=limit, offset=offset,
            material=material, plant=plant, f2=pr_number or None, f3=po_number or None,
            f1=lifecycle_status,
        )

    def reservation_ledger(
        self, *, material=None, plant=None, reservation_number=None, pr_number=None,
        lifecycle_status=None, oar_only=True, reservation_keys: set[Key] | None = None,
        excluded_keys: set[Key] | None = None,
        created_from: date | None = None, created_to: date | None = None,
        required_from: date | None = None, required_to: date | None = None,
        required_by_plan: tuple[set[Key], set[Key]] | None = None,
        limit=None, offset=0,
    ) -> tuple[list[tuple[ReservationLedgerEntry, str | None]], int]:
        """Ledger entries with their SGTXT. ``reservation_keys`` keeps only
        those (reservation, item) pairs -- the session filter, and the AI
        filter. ``excluded_keys`` drops those pairs -- the Non-AI filter
        (8 Dec 2026), still paged in SQL in the same order.
        ``lifecycle_status`` is one status or a set of them (any matches).
        ``created_from`` / ``created_to`` bound RESB-CRDAT (``d2``), inclusive;
        ``required_from`` / ``required_to`` bound the requirement date (``d1``).
        ``required_by_plan`` is (assistant keys, those whose plan window is in
        the range): Required at shows an assistant reservation's plan window,
        so with it the date range keeps those by their window and checks
        ``d1`` only on the rest (user review, 24 Dec 2026).

        Newest created first (10 Dec 2026), then newest reservation number;
        a reservation with no created date goes last."""
        extra = self._created_between(created_from, created_to)
        by_date = []
        if required_from is not None:
            by_date.append(R.d1 >= required_from)
        if required_to is not None:
            by_date.append(R.d1 <= required_to)
        if by_date and required_by_plan is not None and required_by_plan[0]:
            assistant, in_window = required_by_plan
            sap_dated = and_(self._without_reservation_keys(assistant, oar_only=oar_only), *by_date)
            extra.append(
                or_(sap_dated, self._only_reservation_keys(in_window, oar_only=oar_only)) if in_window else sap_dated
            )
        else:
            extra.extend(by_date)
        if excluded_keys:
            extra.append(self._without_reservation_keys(excluded_keys, oar_only=oar_only))
        if lifecycle_status is not None and not isinstance(lifecycle_status, str):
            extra.append(R.f1.in_(sorted(lifecycle_status)))
            lifecycle_status = None
        if reservation_keys is not None:
            numbers = sorted({k[0] for k in reservation_keys})
            if not numbers:
                return [], 0
            extra.append(R.f2.in_(numbers))
        clauses = self._where(
            kinds.RLEDGER, material=material, plant=plant, oar_only=oar_only,
            f1=lifecycle_status, f2=reservation_number or None, f3=pr_number or None, extra=extra,
        )
        if reservation_keys is None:
            # Newest created first (``newest_created_first``), then newest
            # reservation number: by length, then text, which is numeric order
            # for SAP's unpadded RSNUM; a blank number last; one reservation's
            # items in build order.
            no_number = case((or_(R.f2.is_(None), R.f2 == ""), 1), else_=0)
            rows, total = self._page(
                clauses,
                [*self._newest_first(R.d2), no_number, func.length(R.f2).desc(), R.f2.desc(), R.seq],
                limit, offset,
                columns=(R.payload, R.text1),
            )
            return [(codec.decode(ReservationLedgerEntry, json.loads(r.payload)), r.text1) for r in rows], total
        rows = self.db.execute(select(R.payload, R.text1).where(*clauses).order_by(R.seq)).all()
        entries = [(codec.decode(ReservationLedgerEntry, json.loads(r.payload)), r.text1) for r in rows]
        entries = [(e, s) for e, s in entries if (e.reservation_number, e.reservation_item) in reservation_keys]
        entries = newest_created_first(entries, key=lambda pair: pair[0])
        end = None if limit is None else offset + limit
        return entries[offset:end], len(entries)

    def _without_reservation_keys(self, keys: set[Key], *, oar_only: bool):
        """A clause dropping these (reservation, item) pairs.

        The record has the reservation number as a column but not the item.
        So the reservations named are dropped by number, and their other
        items -- a reservation only partly made through the assistant -- are
        put back by record key, read from that handful of reservations only.
        """
        numbers = sorted({number for number, _ in keys})
        rows = self.db.execute(
            select(R.rec_key, R.payload).where(*self._where(kinds.RLEDGER, oar_only=oar_only, extra=[R.f2.in_(numbers)]))
        ).all()
        kept = []
        for row in rows:
            entry = codec.decode(ReservationLedgerEntry, json.loads(row.payload))
            if (entry.reservation_number, entry.reservation_item) not in keys:
                kept.append(row.rec_key)
        dropped = R.f2.notin_(numbers)
        return or_(dropped, R.rec_key.in_(kept)) if kept else dropped

    def _only_reservation_keys(self, keys: set[Key], *, oar_only: bool):
        """A clause keeping only these (reservation, item) pairs, by record
        key (the record holds the reservation number, not the item)."""
        numbers = sorted({number for number, _ in keys})
        rows = self.db.execute(
            select(R.rec_key, R.payload).where(*self._where(kinds.RLEDGER, oar_only=oar_only, extra=[R.f2.in_(numbers)]))
        ).all()
        kept = []
        for row in rows:
            entry = codec.decode(ReservationLedgerEntry, json.loads(row.payload))
            if (entry.reservation_number, entry.reservation_item) in keys:
                kept.append(row.rec_key)
        return R.rec_key.in_(kept) if kept else false()

    def reservation_entries(self, reservation_number: str, reservation_item: str, *, oar_only=True):
        rows = self.db.execute(
            select(R.payload, R.text1)
            .where(*self._where(kinds.RLEDGER, oar_only=oar_only, f2=reservation_number))
            .order_by(R.seq)
        ).all()
        found = [(codec.decode(ReservationLedgerEntry, json.loads(r.payload)), r.text1) for r in rows]
        return [(e, s) for e, s in found if e.reservation_item == reservation_item]

    def material_ranges(self, *, material=None, plant=None, size: int = 2000) -> list[tuple[str, str]]:
        """The ledger's materials in contiguous ranges of about ``size`` --
        how a tenant-wide pass (ACT detection) walks the version in slices."""
        stmt = (
            select(R.material)
            .where(*self._where(kinds.RLEDGER, material=material, plant=plant))
            .distinct()
            .order_by(R.material)
        )
        materials = list(self.db.execute(stmt).scalars())
        return [
            (materials[i], materials[min(i + size, len(materials)) - 1]) for i in range(0, len(materials), size)
        ]

    def ledger_in_range(self, lo: str, hi: str, *, plant=None) -> list[tuple[ReservationLedgerEntry, str | None]]:
        rows = self.db.execute(
            select(R.payload, R.text1)
            .where(*self._where(kinds.RLEDGER, plant=plant, extra=[R.material >= lo, R.material <= hi]))
            .order_by(R.seq)
        ).all()
        return [(codec.decode(ReservationLedgerEntry, json.loads(r.payload)), r.text1) for r in rows]

    def watch_in_range(self, lo: str, hi: str, *, plant=None) -> list[WatchMetric]:
        rows = self.db.execute(
            select(R.payload)
            .where(*self._where(kinds.WATCH, plant=plant, extra=[R.material >= lo, R.material <= hi]))
            .order_by(R.material, R.plant)
        ).scalars()
        return _items(WatchMetric, rows)

    def ledger_for_keys(self, keys: Iterable[Key]) -> list[ReservationLedgerEntry]:
        return self._for_keys(ReservationLedgerEntry, kinds.RLEDGER, keys)

    def ledger_with_sgtxt_since(self, start: date, *, plant=None, material=None, oar_only=True):
        """(entry, SGTXT) for entries required on or after ``start``."""
        rows = self.db.execute(
            select(R.payload, R.text1)
            .where(*self._where(kinds.RLEDGER, plant=plant, material=material, oar_only=oar_only,
                                extra=[R.d1 >= start]))
            .order_by(R.seq)
        ).all()
        return [(codec.decode(ReservationLedgerEntry, json.loads(r.payload)), r.text1) for r in rows]

    def ledger_with_sgtxt_for(self, material: str, plant: str):
        rows = self.db.execute(
            select(R.payload, R.text1)
            .where(*self._where(kinds.RLEDGER, material=material, plant=plant))
            .order_by(R.seq)
        ).all()
        return [(codec.decode(ReservationLedgerEntry, json.loads(r.payload)), r.text1) for r in rows]

    # --- attribution -------------------------------------------------------------

    def attribution(
        self, *, material=None, plant=None, reservation_number=None, pr_number=None,
        oar_only=True, ledger_id: str | None = None, limit=None, offset=0,
    ):
        return self._list(
            ConsumptionAttribution, kinds.ATTRIB, limit=limit, offset=offset,
            material=material, plant=plant, oar_only=oar_only,
            f2=reservation_number or None, f3=pr_number or None,
            extra=[R.rec_key == ledger_id] if ledger_id else (),
        )

    # --- the acquired-vs-plan tab ---------------------------------------------------

    def _plan_vs_where(
        self, *, source=None, status=None, material=None, plant=None, reservation=None, overdue=False
    ) -> list:
        """``overdue`` keeps captured plans with nothing issued whose window
        ended before the version's reference date (``plan_vs_issued.is_overdue``)."""
        extra = (
            [R.f1 == "ASSISTANT", R.f2 == "NOT_ISSUED", R.d1 < self.reference_date] if overdue else []
        )
        return self._where(
            kinds.PLAN_VS, material=material, plant=plant,
            f1=source.upper() if source else None, f2=status.upper() if status else None,
            f3=reservation or None, extra=extra,
        )

    def plan_vs_issued(
        self, *, source=None, status=None, material=None, plant=None, reservation=None, overdue=False,
        limit=None, offset=0,
    ) -> tuple[list[PlanVsIssuedRow], int]:
        """Plan and SAP reservation rows, latest due date first, undated last."""
        rows, total = self._page(
            self._plan_vs_where(
                source=source, status=status, material=material, plant=plant, reservation=reservation,
                overdue=overdue,
            ),
            [*self._newest_first(R.d1), R.seq], limit, offset,
        )
        return [from_payload(json.loads(r.payload)) for r in rows], total

    def _count(self, clauses: list) -> int:
        return self.db.execute(select(func.count()).select_from(R).where(*clauses)).scalar_one()

    def plan_vs_issued_counts(
        self, *, source=None, status=None, material=None, plant=None, reservation=None, overdue=False
    ):
        """``total`` under every filter; ``by_source`` under all but the source
        filter, ``by_status`` under all but the status one, and ``overdue``
        under all but the status and overdue ones -- so each filter's options
        show what picking them would give."""
        scope = {"material": material, "plant": plant, "reservation": reservation}
        return {
            "total": self._count(self._plan_vs_where(source=source, status=status, overdue=overdue, **scope)),
            "by_source": self._counts(self._plan_vs_where(status=status, overdue=overdue, **scope), R.f1),
            "by_status": self._counts(self._plan_vs_where(source=source, overdue=overdue, **scope), R.f2),
            "overdue": self._count(self._plan_vs_where(source=source, overdue=True, **scope)),
        }

    # --- GRNI and usage -----------------------------------------------------------

    def grni(
        self, *, plant=None, material=None, min_days=None, max_days=None, outstanding=None, oar_only=True,
        limit=None, offset=0,
    ):
        """``max_days`` bounds the age from above (an age band); ``outstanding``
        keeps the lines past their due date (d2). A row written before d2
        existed has none and is not counted outstanding until the next re-age."""
        extra = [R.n1 >= min_days] if min_days is not None else []
        if max_days is not None:
            extra.append(R.n1 <= max_days)
        if outstanding:
            extra.append(R.d2 < self.reference_date)
        rows, total = self._page(
            self._where(kinds.GRNI, plant=plant, material=material, oar_only=oar_only, extra=extra),
            [R.n1.desc(), R.material, R.plant, R.rec_key], limit, offset,
        )
        items = []
        for r in rows:
            ledger, outstanding, days, scope = json.loads(r.payload)
            items.append(
                GrniEntry(
                    ledger=codec.decode(LegacyLedgerEntry, ledger),
                    outstanding_quantity=Decimal(outstanding),
                    days_since_gr=days,
                    material_scope=MaterialScope(scope),
                )
            )
        return items, total

    def usage(
        self, *, plant=None, material=None, aging_band=None, oar_only=True, limit=None, offset=0,
        excluded: Iterable[tuple[str, str]] = (),
    ):
        """(key, series, stock, scope) per material-plant, most issued first.
        ``excluded`` (material, plant) pairs are left out -- VZI's internal
        materials; a material is matched with and without its 18-digit padding."""
        drop = [
            and_(R.material.in_(padded_forms(m)), R.plant == p) for m, p in excluded
        ]
        rows, total = self._page(
            self._where(kinds.USAGE, plant=plant, material=material, oar_only=oar_only,
                        f1=aging_band.upper() if aging_band else None,
                        extra=[not_(or_(*drop))] if drop else ()),
            [R.n1.desc(), R.material, R.plant], limit, offset,
            columns=(R.material, R.plant, R.f2, R.payload),
        )
        return [self._usage_row(r) for r in rows], total

    def usage_for(self, material: str, plant: str):
        row = self.db.execute(
            select(R.material, R.plant, R.f2, R.payload)
            .where(*self._where(kinds.USAGE, material=material, plant=plant))
            .limit(1)
        ).first()
        return self._usage_row(row) if row else None

    @staticmethod
    def _usage_row(row):
        payload = json.loads(row.payload)
        series = tuple(
            MonthlyConsumption(month=m, issued_quantity=Decimal(i), issue_count=c, received_quantity=Decimal(r))
            for m, i, c, r in payload["s"]
        )
        stock = Decimal(payload["st"]) if payload.get("st") is not None else None
        return (row.material, row.plant), series, stock, row.f2

    def is_oar(self, material: str, plant: str) -> bool:
        return (
            self.db.execute(
                select(func.count()).select_from(R).where(*self._where(kinds.OAR_KEY, material=material, plant=plant))
            ).scalar_one()
            > 0
        )

    def watch_for_keys(self, keys: Iterable[Key]) -> dict[Key, WatchMetric]:
        return {(m.material, m.plant): m for m in self._for_keys(WatchMetric, kinds.WATCH, keys)}

    # --- the legacy exception queue, with captured plans applied -----------------

    def _captured_overlay(
        self, plans: list[ConsumptionPlan], *, plant=None, material=None
    ) -> tuple[set[Key], list[ExceptionQueueItem]]:
        """The material-plants captured plans touch, and their queue
        recomputed with every plan -- ``snapshot.exception_queue``'s rule."""
        captured = [p for p in plans if p.source is PlanSource.CAPTURED]
        keys = {
            (p.material, p.plant)
            for p in captured
            if (not plant or p.plant == plant) and (not material or p.material == material)
        }
        if not keys:
            return set(), []
        key_plans = [p for p in plans if (p.material, p.plant) in keys]
        watch = sorted(self.watch_for_keys(keys).values(), key=lambda m: (m.material, m.plant))
        items = exception_queue_from(
            self.ledger_for_keys(keys), key_plans, watch, get_i13_config(), as_of=self.reference_date
        )
        return keys, [i for i in items if (i.material, i.plant) in keys]

    def _not_keys(self, keys: set[Key]) -> list:
        return [~or_(*(and_(R.material == m, R.plant == p) for m, p in keys))] if keys else []

    def exception_queue(
        self, plans: list[ConsumptionPlan], *, plant=None, material=None,
        exception_type: str | None = None, status: str | None = None,
        limit: int | None = None, offset: int = 0,
    ) -> tuple[list[ExceptionQueueItem], int]:
        keys, overlay = self._captured_overlay(plans, plant=plant, material=material)
        wanted_type = exception_type.upper() if exception_type else None
        wanted_status = status.upper() if status else None
        overlay = [
            i for i in overlay
            if (wanted_type is None or i.type.value == wanted_type)
            and (wanted_status is None or i.status.value == wanted_status)
        ]
        base = self._where(
            kinds.EXCEPTION, plant=plant, material=material, f1=wanted_type, f2=wanted_status,
            extra=self._not_keys(keys),
        )
        if not overlay:
            rows, total = self._page(base, [R.n1, R.seq], limit, offset)
            return _items(ExceptionQueueItem, (r.payload for r in rows)), total

        # Plan breaches, then no-plan, then GRNI, as the in-memory queue: the
        # stored rows of each type, then the recomputed ones of that type.
        per_type = dict(
            self.db.execute(select(R.f1, func.count()).where(*base).group_by(R.f1)).all()
        )
        segments: list[tuple[str, int, list[ExceptionQueueItem]]] = []
        for t in sorted(ExceptionType, key=lambda t: kinds.EXCEPTION_RANK[t]):
            segments.append((t.value, per_type.get(t.value, 0), [i for i in overlay if i.type is t]))
        total = sum(n + len(extra) for _, n, extra in segments)
        end = total if limit is None else min(total, offset + limit)
        page: list[ExceptionQueueItem] = []
        position = 0
        for type_value, stored, extra in segments:
            for count, source in ((stored, "stored"), (len(extra), "overlay")):
                lo, hi = position, position + count
                take_from, take_to = max(offset, lo), min(end, hi)
                if take_from < take_to:
                    if source == "stored":
                        rows = self.db.execute(
                            select(R.payload).where(*base, R.f1 == type_value).order_by(R.seq)
                            .offset(take_from - lo).limit(take_to - take_from)
                        ).scalars()
                        page.extend(_items(ExceptionQueueItem, rows))
                    else:
                        page.extend(extra[take_from - lo : take_to - lo])
                position = hi
        return page, total

    def exception_counts(self, plans: list[ConsumptionPlan], *, plant=None, material=None) -> Counter:
        keys, overlay = self._captured_overlay(plans, plant=plant, material=material)
        counts: Counter = Counter()
        for type_value, n in self.db.execute(
            select(R.f1, func.count())
            .where(*self._where(kinds.EXCEPTION, plant=plant, material=material, extra=self._not_keys(keys)))
            .group_by(R.f1)
        ).all():
            counts[ExceptionType(type_value)] += n
        for item in overlay:
            counts[item.type] += 1
        return counts

    # --- the summary -------------------------------------------------------------

    def summary(self, plans: list[ConsumptionPlan], *, plant=None, material=None) -> I13Summary:
        bands = dict(
            self.db.execute(
                select(R.f1, func.count())
                .where(*self._where(kinds.OAR_KEY, plant=plant, material=material))
                .group_by(R.f1)
            ).all()
        )
        # Same rows as the positions above, each material counted once.
        unique_materials = self.db.execute(
            select(func.count(func.distinct(R.material))).where(
                *self._where(kinds.OAR_KEY, plant=plant, material=material)
            )
        ).scalar_one()
        exceptions = self.exception_counts(plans, plant=plant, material=material)
        candidates = self.db.execute(
            select(func.count()).select_from(R).where(*self._where(kinds.RECLASS, plant=plant, material=material, f1="Y"))
        ).scalar_one()
        reference = sum(
            1 for p in self.reference_plans
            if (not plant or p.plant == plant) and (not material or p.material == material)
        )
        return I13Summary(
            total_oar_positions=sum(bands.values()),
            fast_moving_count=bands.get(AgingBand.FAST.value, 0),
            slow_moving_count=bands.get(AgingBand.SLOW.value, 0),
            non_moving_count=bands.get(AgingBand.NON_MOVING.value, 0),
            gr_not_issued_30_day_count=exceptions[ExceptionType.GR_NOT_ISSUED_30_DAY],
            plan_breach_count=exceptions[ExceptionType.PLAN_BREACH],
            no_plan_count=exceptions[ExceptionType.NO_PLAN],
            reclassification_candidate_count=candidates,
            valuation_is_mocked=True,
            reference_plan_count=reference,
            unique_oar_materials=unique_materials,
        )

    # --- FR-6 validation inputs, read for the rows a report names -----------
    #
    # The in-memory snapshot kept every issue movement and every receipt date
    # for validation's sake. The store does not: validation asks for the
    # material-plants and PO lines its reports actually list, from this
    # version's indexed work tables.

    def _work(self):
        from app.initiatives.i13.snapshot_store.work_tables import WorkTables

        return WorkTables(self.version)

    def issue_events_for(self, keys: Iterable[Key]) -> dict[Key, list[dict]]:
        from sqlalchemy import bindparam, text

        from app.initiatives.i13.movements import ISSUE_TYPES, reversal_types_for
        from app.integrations.sap.postgres_movements import _to_movement_row

        wanted = sorted(set(ISSUE_TYPES) | reversal_types_for(ISSUE_TYPES))
        keys = set(keys)
        materials = sorted({m for m, _ in keys})
        found: dict[Key, list[dict]] = {}
        stmt = text(
            "SELECT material, plant, movement_type, quantity, posting_date, purchase_order, item "
            f"FROM {self._work().mov} WHERE material IN :materials AND movement_type IN :types"
        ).bindparams(bindparam("materials", expanding=True), bindparam("types", expanding=True))
        for start in range(0, len(materials), 500):
            for record in self.db.execute(stmt, {"materials": materials[start : start + 500], "types": wanted}):
                row = _to_movement_row(record)
                key = (row["Matnr"], row["Werks"])
                if key in keys:
                    found.setdefault(key, []).append(row)
        return found

    def movement_history_start(self) -> date | None:
        from sqlalchemy import text

        first = self.db.execute(text(f"SELECT MIN(posting_date) FROM {self._work().mov}")).scalar()
        return date.fromisoformat(first) if first else None

    def po_lines_for(self, lines: Iterable[Key]) -> tuple[dict[Key, str], dict[Key, frozenset[date]]]:
        """(PO, item) -> plant, and -> its 101 receipt dates, for these lines."""
        from sqlalchemy import bindparam, text

        from app.initiatives.i13.movements import RECEIPT_TYPES

        lines = set(lines)
        documents = sorted({po for po, _ in lines if po})
        plants: dict[Key, str] = {}
        receipts: dict[Key, set[date]] = {}
        work = self._work()
        po_stmt = text(
            f"SELECT purchasing_document, item, plant FROM {work.po} WHERE purchasing_document IN :docs"
        ).bindparams(bindparam("docs", expanding=True))
        gr_stmt = text(
            f"SELECT purchasing_document, item, movement_type, posting_date FROM {work.gr} "
            "WHERE purchasing_document IN :docs"
        ).bindparams(bindparam("docs", expanding=True))
        for start in range(0, len(documents), 500):
            chunk = {"docs": documents[start : start + 500]}
            for r in self.db.execute(po_stmt, chunk):
                key = (r.purchasing_document.strip(), r.item.strip())
                if key in lines:
                    plants[key] = r.plant.strip()
            for r in self.db.execute(gr_stmt, chunk):
                key = (r.purchasing_document.strip(), r.item.strip())
                if key in lines and (r.movement_type or "").strip() in RECEIPT_TYPES and r.posting_date:
                    receipts.setdefault(key, set()).add(date.fromisoformat(r.posting_date))
        return plants, {k: frozenset(v) for k, v in receipts.items()}

    def ordered_quantities_for(self, lines: Iterable[Key]) -> dict[Key, Decimal]:
        """(PO, item) -> EKPO-MENGE, for these lines -- the ledger page's own.

        Read at the route rather than stored on the ledger entry: a stored
        field changes the snapshot's schema signature, and the served version
        becomes unreadable until a full rebuild. The PO work table already
        holds the quantity, indexed on (purchasing_document, item).
        """
        from sqlalchemy import bindparam, text

        from app.integrations.sap.postgres_movements import _decimal

        lines = set(lines)
        documents = sorted({po for po, _ in lines if po})
        found: dict[Key, Decimal] = {}
        stmt = text(
            f"SELECT purchasing_document, item, order_quantity FROM {self._work().po} "
            "WHERE purchasing_document IN :docs"
        ).bindparams(bindparam("docs", expanding=True))
        for start in range(0, len(documents), 500):
            for r in self.db.execute(stmt, {"docs": documents[start : start + 500]}):
                key = (r.purchasing_document.strip(), r.item.strip())
                if key in lines:
                    found[key] = _decimal(r.order_quantity)
        return found

    def pr_details_for(self, lines: Iterable[Key]) -> dict[Key, PrDetails]:
        """(PR, item) -> EBAN-BADAT and EBAN-ERNAM, for these lines -- the
        procurement lines page's own (8 Dec 2026).

        Read at the route, as :meth:`ordered_quantities_for` is, from the PR
        work table (indexed on purchase_requisition): nothing new is stored
        on the line, so no rebuild is forced. ``SELECT *`` because a version
        built before 8 Dec has no ``created_by`` column; its lines get the
        date and no user until the next build.
        """
        from sqlalchemy import bindparam, text

        from app.integrations.sap.postgres_procurement import _date_or_none, _text_or_none

        lines = set(lines)
        documents = sorted({pr for pr, _ in lines if pr})
        found: dict[Key, PrDetails] = {}
        stmt = text(f"SELECT * FROM {self._work().pr} WHERE purchase_requisition IN :docs").bindparams(
            bindparam("docs", expanding=True)
        )
        for start in range(0, len(documents), 500):
            for r in self.db.execute(stmt, {"docs": documents[start : start + 500]}).mappings():
                key = ((r["purchase_requisition"] or "").strip(), (r["item_of_requisition"] or "").strip())
                if key in lines:
                    found[key] = PrDetails(
                        _date_or_none(r.get("requisition_date")), _text_or_none(r.get("created_by"))
                    )
        return found

    def open_po_lines(self, material: str, plant: str) -> list[OpenPoLine]:
        """The PO lines behind this material+plant's open-PO quantity, with the
        PO's creation date and creator (11 Dec 2026). The chain gives ordered and
        received; the ledger, built from the same ``po_lines`` rule as the
        total, says which lines SAP has closed."""
        entries, _ = self.procurement_chain(material=material, plant=plant)
        closed = set()
        for status in (ProcurementStatus.CLOSED, ProcurementStatus.NOT_AN_ORDER):
            ledger, _ = self.legacy_ledger(
                material=material, plant=plant, oar_only=False, procurement_status=status.value
            )
            closed |= {(e.po_number, e.po_item) for e in ledger if e.po_number}
        return with_po_details(open_po_lines(entries, closed), self.po_details_for)

    def po_details_for(self, lines: Iterable[Key]) -> dict[Key, PoDetails]:
        """(PO, item) -> EKKO-AEDAT and EKKO-ERNAM, for these lines (8 Dec
        2026): the PO step of a procurement line's tracker.

        From the PO header work table (9 Dec 2026), one row per PO: every
        item of a PO has its header's date and creator. A version without
        that table -- built or re-aged from a build before it -- is read the
        8 Dec way, from the PO work table with ``SELECT *``: a build that old
        has neither column, so its lines get nothing until the next build.
        """
        from sqlalchemy import bindparam, inspect, text

        from app.integrations.sap.postgres_procurement import _date_or_none, _text_or_none

        def details(r) -> PoDetails:
            created_on = r.get("po_created_on")
            return PoDetails(
                created_on if isinstance(created_on, date) else _date_or_none(created_on),
                _text_or_none(r.get("po_created_by")),
            )

        lines = set(lines)
        documents = sorted({po for po, _ in lines if po})
        found: dict[Key, PoDetails] = {}
        work = self._work()
        if inspect(self.db.connection()).has_table(work.pohead):
            stmt = text(
                f"SELECT purchasing_document, po_created_by, po_created_on FROM {work.pohead} "
                "WHERE purchasing_document IN :docs"
            ).bindparams(bindparam("docs", expanding=True))
            headers: dict[str, PoDetails] = {}
            for start in range(0, len(documents), 500):
                for r in self.db.execute(stmt, {"docs": documents[start : start + 500]}).mappings():
                    headers[(r["purchasing_document"] or "").strip()] = details(r)
            return {line: headers[line[0]] for line in lines if line[0] in headers}

        stmt = text(f"SELECT * FROM {work.po} WHERE purchasing_document IN :docs").bindparams(
            bindparam("docs", expanding=True)
        )
        for start in range(0, len(documents), 500):
            for r in self.db.execute(stmt, {"docs": documents[start : start + 500]}).mappings():
                key = ((r["purchasing_document"] or "").strip(), (r["item"] or "").strip())
                if key in lines:
                    found[key] = details(r)
        return found

    def reservation_dates_for(self, lines: Iterable[Key]) -> dict[Key, date | None]:
        """(RSNUM, RSPOS) -> RESB-CRDAT, for these lines: when the reservation
        that raised a procurement line was created (8 Dec 2026), for the
        Reservation step of its tracker.

        Read at the route from the reservation work table (indexed on
        reservation), as :meth:`pr_details_for` is. ``created_on`` has been in
        that table since RECORD_LAYOUT 11, so every served version has it.
        """
        from sqlalchemy import bindparam, text

        from app.integrations.sap.postgres_reservation import _any_date

        lines = set(lines)
        documents = sorted({rsnum for rsnum, _ in lines if rsnum})
        found: dict[Key, date | None] = {}
        stmt = text(
            f"SELECT reservation, item_no_stock_transfer_reserv, created_on FROM {self._work().resb} "
            "WHERE reservation IN :docs"
        ).bindparams(bindparam("docs", expanding=True))
        for start in range(0, len(documents), 500):
            for r in self.db.execute(stmt, {"docs": documents[start : start + 500]}):
                key = ((r.reservation or "").strip(), (r.item_no_stock_transfer_reserv or "").strip())
                if key in lines:
                    found[key] = _any_date(r.created_on)
        return found

    def current_plans(self) -> list[ConsumptionPlan]:
        """Reference plans (as of this version) + captured plans (live)."""
        return list(self.reference_plans) + load_captured_plans(self.db)
