"""What each kind of stored item is, and what its filter columns hold.

Every ``i13_snapshot_record`` row is one item of one kind. ``payload`` is the
item (``codec``); the other columns are only there to be filtered, sorted and
paged on in SQL, and mean something different per kind:

=========== ============================ ===================================================
kind        item                         columns
=========== ============================ ===================================================
watch       WatchMetric                  f1 aging band, f2 acquired-vs-plan, f3 GRNI Y/N
movement    MovementMetrics              f1 aging band
oarkey      (none)                       one per OAR material-plant; f1 its aging band
rledger     ReservationLedgerEntry       rec_key ledger id, f1 lifecycle, f2 reservation,
                                         f3 PR, d1 requirement date, d2 created (CRDAT),
                                         text1 SGTXT
lledger     LegacyLedgerEntry            rec_key ledger id, d1 sort date, d2 created
                                         (PR BADAT, else a direct PO's AEDAT)
chain       PartialLedgerEntry           rec_key ledger id, f1 lifecycle, f2 PR, f3 PO
attrib      ConsumptionAttribution       rec_key ledger id, f2 reservation, f3 PR
reclass     ReclassificationCandidate    f1 candidate Y/N
usage       monthly series + stock       f1 WATCH aging band, f2 material scope, n1 issued
grni        GrniEntry (a PO line)        rec_key ledger id, n1 days since GR, d2 due
                                         for issue (plan date, else GR + 3 months)
exception   ExceptionQueueItem           rec_key id, f1 type, f2 status, n1 type rank
planvs      PlanVsIssuedRow (JSON)       rec_key row id, f1 source, f2 status,
                                         f3 first reservation, d1 due date, text1 session
=========== ============================ ===================================================

``oar`` is the item's material-plant classified OAR, for every kind.

Some kinds are measured against the reference date and some are not
(``DATED_KINDS`` / ``UNDATED_KINDS``): a new day re-ages the first and copies
the second, rather than rebuilding everything (``builder.reage``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.initiatives.i13 import grni_ageing
from app.initiatives.i13.ledger_compat import LegacyLedgerEntry, delivery_state, procurement_view
from app.initiatives.i13.models import (
    ConsumptionAttribution,
    ExceptionQueueItem,
    ExceptionType,
    MovementMetrics,
    PartialLedgerEntry,
    ReclassificationCandidate,
    ReservationLedgerEntry,
    WatchMetric,
)
from app.initiatives.i13.plan_vs_issued import PlanVsIssuedRow, to_payload
from app.initiatives.i13.snapshot_store import codec

#: Bumped when a kind starts storing a new column beside its payload. It is
#: part of the I13 fingerprint, so a deploy that changes it rebuilds (inside
#: the build window) while the version already stored keeps serving -- unlike a
#: change to a stored type, which makes that version unreadable at once.
#: 2 (20 Oct 2026): lledger's statuses and sort date; watch's last movement.
#: 3 (28 Oct 2026): grni holds a PO line (LegacyLedgerEntry) and its scope.
#: 4 (30 Oct 2026): watch's acquired-vs-plan measures issued on each plan's own
#: reservations, and its f2 can hold NO_RESERVATION. Same columns, new values.
#: 5 (2 Nov 2026): planvs, the acquired-vs-plan tab's plan and SAP reservation rows.
#: 6 (2 Nov 2026): planvs statuses: awaiting reservation, not due yet, on, below
#: or above plan.
#: 7 (5 Nov 2026): lledger's utilisation status is NOT_TRACKED on a line no
#: reservation raised (ledger_compat.procurement_view).
#: 8 (18 Nov 2026): planvs statuses by issue: awaiting reservation, not,
#: partially or fully issued. Overdue is a captured plan's only.
#: 9 (25 Nov 2026): usage holds every OAR position, a never-issued one as a row
#: of zero months, so the Usage pattern count is the dashboard's OAR count.
#: 10 (27 Nov 2026): rledger payloads carry created_on (RESB-CRDAT), read at
#: build time instead of from the n_resb view on every Ledger page.
#: 11 (3 Dec 2026): rledger payloads carry created_by (RKPF-USNAM), the
#: Ledger's requester for a Non-AI reservation.
#: 12 (7 Dec 2026): rledger payloads carry goods_recipient (RESB-WEMPF), the
#: Reservations tab's Requester; created_by becomes its Created by.
#: 13 (10 Dec 2026): rledger and lledger keep their SAP created date in d2,
#: for the Ledger tabs' created-date range.
#: 14 (18 Dec 2026): grni keeps its due-for-issue date in d2 (plan date, else
#: GR + 3 months), for the GR-not-issued ageing filter (user review).
#: 15 (24 Dec 2026): lledger keeps PR created at (EBAN-BADAT) alone in d2 and
#: PO created at (EKKO-AEDAT) in n1 as yyyymmdd, for separate PR / PO created
#: at filters (user review). n1 rather than a new date column: the column
#: needs no migration, so no screen breaks between deploy and alembic.
RECORD_LAYOUT = 15

WATCH = "watch"
MOVEMENT = "movement"
OAR_KEY = "oarkey"
RLEDGER = "rledger"
LLEDGER = "lledger"
CHAIN = "chain"
ATTRIB = "attrib"
RECLASS = "reclass"
USAGE = "usage"
GRNI = "grni"
EXCEPTION = "exception"
PLAN_VS = "planvs"

#: Kinds measured against the reference date (days since an issue or a GR,
#: the 12-month window, plan grace, the usage months kept). A re-age
#: recomputes exactly these (``builder.reage``).
#: planvs is dated too: "not due yet" is measured against the date, and a
#: re-age is when plans captured since the build are taken in.
DATED_KINDS = (WATCH, MOVEMENT, OAR_KEY, RECLASS, USAGE, GRNI, EXCEPTION, PLAN_VS)
#: Kinds that depend only on the SAP rows: a re-age copies them unchanged.
#: ``test_snapshot_store_memory`` proves they do not move with the date.
UNDATED_KINDS = (RLEDGER, LLEDGER, CHAIN, ATTRIB)

#: Every dataclass a payload can hold -- what the schema signature covers.
STORED_TYPES = (
    WatchMetric,
    MovementMetrics,
    ReservationLedgerEntry,
    LegacyLedgerEntry,
    PartialLedgerEntry,
    ConsumptionAttribution,
    ReclassificationCandidate,
    ExceptionQueueItem,
)

#: The legacy queue's order: plan breaches, then no-plan, then GRNI.
EXCEPTION_RANK = {
    ExceptionType.PLAN_BREACH: 0,
    ExceptionType.NO_PLAN: 1,
    ExceptionType.GR_NOT_ISSUED_30_DAY: 2,
}


def signature() -> str:
    return codec.schema_signature(STORED_TYPES)


@dataclass
class Record:
    """One row of ``i13_snapshot_record``, before ``version``/``seq``."""

    kind: str
    material: str
    plant: str
    oar: bool
    payload: str
    rec_key: str | None = None
    f1: str | None = None
    f2: str | None = None
    f3: str | None = None
    n1: Decimal | None = None
    d1: date | None = None
    d2: date | None = None
    text1: str | None = None


def _yn(flag: bool) -> str:
    return "Y" if flag else "N"


def _clip(value: str | None, length: int) -> str | None:
    return value[:length] if value else value


def _p(item: Any) -> str:
    return codec.dumps(codec.encode(item))


def watch(m: WatchMetric, oar: bool) -> Record:
    return Record(
        WATCH, m.material, m.plant, oar, _p(m),
        f1=m.aging_band.value, f2=m.acquired_vs_plan_status.value, f3=_yn(m.gr_not_issued_flag),
        # "Most recent activity first" sorts on this.
        d1=m.last_movement_date,
    )


def movement(m: MovementMetrics, oar: bool) -> Record:
    return Record(MOVEMENT, m.material, m.plant, oar, _p(m), f1=m.aging_band.value)


def oar_key(material: str, plant: str, band: str) -> Record:
    return Record(OAR_KEY, material, plant, True, "[]", f1=band)


def rledger(e: ReservationLedgerEntry, sgtxt: str | None) -> Record:
    return Record(
        RLEDGER, e.material, e.plant, e.material_scope.value == "OAR", _p(e),
        rec_key=e.ledger_id, f1=e.lifecycle_status.value, f2=e.reservation_number, f3=e.pr_number,
        d1=e.requirement_date, d2=e.created_on, text1=_clip(sgtxt, 400),
    )


def lledger(
    e: LegacyLedgerEntry, oar: bool, sort_date: date | None = None, po_created_on: date | None = None
) -> Record:
    """The procurement view's filters live beside the payload so they run in
    SQL over every line: procurement status, utilisation status, delivery
    state, and the linkage status the header counts. ``sort_date`` -- the PR
    date (EBAN-BADAT), else the first goods receipt -- orders it newest first.

    ``d2`` is PR created at (EBAN-BADAT), on a line with a PR; ``n1`` is PO
    created at (EKKO-AEDAT, ``po_created_on``) as yyyymmdd, on a line with a
    PO (:func:`date_number`). Each is its own filter (24 Dec 2026)."""
    return Record(
        LLEDGER, e.material, e.plant, oar, _p(e), rec_key=e.ledger_id,
        f1=e.procurement_status.value, f2=procurement_view(e).utilisation_status.value, f3=delivery_state(e),
        d1=sort_date or e.first_gr_date, d2=sort_date if e.pr_number else None,
        n1=date_number(po_created_on) if e.po_number else None,
        text1=e.linkage_status.value,
    )


def date_number(day: date | None) -> Decimal | None:
    """A day as the number yyyymmdd, for a date kept in the numeric ``n1``:
    numbers order and compare as the days do."""
    return None if day is None else Decimal(day.year * 10000 + day.month * 100 + day.day)


def chain(e: PartialLedgerEntry, oar: bool) -> Record:
    return Record(
        CHAIN, e.material, e.plant, oar, _p(e),
        rec_key=e.ledger_id, f1=e.lifecycle_status.value, f2=e.pr_number, f3=e.po_number,
    )


def attrib(a: ConsumptionAttribution, oar: bool, pr_number: str | None) -> Record:
    return Record(
        ATTRIB, a.material, a.plant, oar, _p(a),
        rec_key=a.ledger_id, f2=a.reservation_number, f3=pr_number,
    )


def reclass(c: ReclassificationCandidate, oar: bool) -> Record:
    return Record(RECLASS, c.material, c.plant, oar, _p(c), f1=_yn(c.candidate_flag))


def usage(
    material: str, plant: str, scope: str, series, stock: Decimal | None, band: str | None
) -> Record:
    """``series``: MonthlyConsumption items, oldest month first."""
    total = sum((m.issued_quantity for m in series), Decimal(0))
    payload = {
        "s": [[m.month, str(m.issued_quantity), m.issue_count, str(m.received_quantity)] for m in series],
        "st": None if stock is None else str(stock),
    }
    return Record(USAGE, material, plant, scope == "OAR", codec.dumps(payload), f1=band, f2=scope, n1=total)


def grni(entry: LegacyLedgerEntry, scope: str, outstanding: Decimal, days: int) -> Record:
    """One PO line of ``ledger_compat.grni_lines``; ``scope`` its MaterialScope value."""
    payload = codec.dumps([codec.encode(entry), str(outstanding), days, scope])
    # d2: when the stock is due for issue, so "outstanding" filters in SQL (user review, Dec 2026).
    due = grni_ageing.due_date(entry.latest_gr_date, entry.next_planned_issue_date) if entry.latest_gr_date else None
    return Record(
        GRNI, entry.material, entry.plant, scope == "OAR", payload,
        rec_key=entry.ledger_id, n1=Decimal(days), d2=due,
    )


def exception(item: ExceptionQueueItem, oar: bool) -> Record:
    return Record(
        EXCEPTION, item.material, item.plant, oar, _p(item),
        rec_key=item.id, f1=item.type.value, f2=item.status.value, n1=Decimal(EXCEPTION_RANK[item.type]),
    )


def planvs(row: PlanVsIssuedRow) -> Record:
    """One acquired-vs-plan tab row. Its payload is plain JSON
    (``plan_vs_issued.to_payload``), so adding the kind left the schema
    signature -- and the version already served -- as they were."""
    return Record(
        PLAN_VS, row.material, row.plant, row.oar, codec.dumps(to_payload(row)),
        rec_key=row.row_id, f1=row.source.value, f2=row.status.value,
        f3=row.reservations[0].split("/")[0] if row.reservations else None,
        d1=row.due_date, text1=_clip(row.session_id, 400),
    )
