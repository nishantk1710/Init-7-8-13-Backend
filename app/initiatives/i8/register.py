"""W5.2 -- the repair status register, at material + repair-PO-line grain.

One row per material + purchase-order line, keyed on ``(EBELN, EBELP)``.

Not one row per material, and not one per purchase order. A single repair PO
carries several lines -- different materials, or the same material in separate
batches sent at different times -- and each line has its own schedule-line
delivery date and its own quantity. They go out and come back independently.
Aggregate to the material and you can no longer say "this one is 60 days late
while that one is not due for a month", which is the entire point of the line.

The three rulings this module exists to honour
----------------------------------------------

**Pstyp is applied in Python, never in the query** (:func:`is_repair_line`).
SAP's OData service accepts a ``$filter`` on ``Pstyp``, answers HTTP 200, and
ignores it -- returning rows that do not match. There is no error to catch; the
call looks like it worked. It is verdict IGNORED in
``data-generator/discovery/filter_support.csv`` and failure item F1 in failure
report v3. Reading Postgres today this is moot, because our own database honours
every filter. The predicate stays in Python anyway so it is still correct at
cutover with no rewrite, and so it lives in one place that can be tested.

**ZREP corroborates, it never gates.** Item category 3 appears on ZREP documents
and nowhere else -- zero false positives across 62,000+ non-ZREP lines -- but
only 770 of the 1,225 repair lines have an EKKO header in this extract at all.
``raw_ekko`` starts at 07-Jan-2025 while ``raw_ekpo`` reaches further back. An
inner join to pick up the document type silently drops 455 genuine repair lines,
37% of the register. So the header is LEFT JOINed and displayed, and the gate is
item category alone. (By the 15-Oct data "nowhere else" no longer held: 49 ZDOM
lines carry item category 3 as well, all closed or deleted, and one RFQ -- see
the next ruling. Gating on ZREP would drop an open ZDOM line, so it still does
not gate.)

**A request for quotation is not an order** (:func:`is_rfq_line`). Ruled
21-Oct-2026. RFQ 6000016330/10 (document type AN) carries item category 3, so
it passed the gate. SAP never ticks "Delivery completed" on an RFQ, so it sat in
the register as open, with a quantity of 0: 105 open lines against 104 under
repair. It is the one test that needs the header, so a line with no header is
kept -- there is nothing to say it is an RFQ.

**Open is SAP's call: the "Delivery completed" flag** (:func:`is_delivery_completed`).
Ruled 19-Oct-2026. The register lists only the repair lines SAP still has
open -- EKPO.ELIKZ not set, and the line neither deleted nor blocked -- and
nothing else. Until then it decided from goods receipts, so it called 644 lines
open that SAP had closed (ticked "Delivery completed", nothing received against
640 of them) and showed ~732 open lines where SAP's own count was ~106; on the
15-Oct data the new rule gives 104. A line SAP has closed is not in the
register whatever came back against it. The flag is tested in Python beside the
Pstyp test, not in the query: the OData probe never tested a filter on Elikz
(NOT_TESTED in ``filter_support.csv``), and a filter SAP has not been shown to
honour is not one to rely on.

**A line received in full is not out for repair** (:func:`is_fully_received`).
Ruled 4-Nov-2026. Buyers do not always tick "Delivery completed" when the
repaired unit comes back, and stores post the 541 on the day of the receipt, so
such a line read "At Vendor" and overdue for months after the unit was back on
the shelf -- and the assistant counted it twice, once in stock and once on
repair. The goods receipts on the line (MSEG 101, less 102 reversals, less 122
returns to the vendor plus their 123 reversals) are read for that one purpose:
a line received in full is left out and counted
(``excluded_received_lines``); a line received in part stays, with only the
units still out.

What the data will and will not support
---------------------------------------
Stages 3 to 5 of the lifecycle (PO raised, dispatched, at vendor) can be
assembled per PO line. Stage 6, received, is not shown: a line in the register
has not been closed, and a closed one is not in it. Removal from the machine
(MSEG 261 / 201) is not a stage at all since 27-Oct-2026 (ruled 26-Oct): those
movements carry no PO reference whatsoever, so SAP has no record of removal
that could be tied to a line, and the stage was dropped rather than linked by a
guess. The condition declaration comes from this platform's own attestations,
not from SAP.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db import MSSQL
from app.core.logging import get_logger
from app.initiatives.i8.aging import (
    OVERDUE,
    aging_bucket,
    days_between,
    days_remaining,
    elapsed_days,
    overdue_state,
)
from app.initiatives.i8.config import I8Settings, get_i8_settings
from app.initiatives.i8.material_number import is_eighty_series
from app.initiatives.i8.staged import Sources, reading
from app.shared.sql_lists import fetch_in_chunks

logger = get_logger(__name__)

ZERO = Decimal(0)

# Repair status, two members of the frontend's RepairStatus union.
#
# Every line in the register is open in SAP, so it is one of these two. The
# union's other members are never emitted:
#
#   "PR Raised"           the register is built from PO lines, so a PO always
#                         exists by construction. A repair PR with no PO yet
#                         is found by requisitions.py (27-Oct-2026), which
#                         owns that status (requisitions.PR_RAISED).
#   "Received", "Closed"  not since 19-Oct-2026: a line SAP has closed is not
#                         in the register, and since 4-Nov-2026 nor is one
#                         received in full.
#
# "In Transit Return" was removed from the union on 07-Oct-2026: it is not an
# FRS stage, and nothing in MSEG or EKBE distinguishes "the vendor has shipped
# it back" from "still at the vendor".
PO_ISSUED = "PO Issued"
AT_VENDOR = "At Vendor"

# RepairLine.line_status. Two values, not three: "Cancelled" was proposed on
# 19-Oct-2026 but a deleted line is still never built, so there is nothing for
# a third value to describe. Add it when deleted lines are listed, not before.
OPEN = "OPEN"
CLOSED = "CLOSED"

#: What a register line IS, once the register holds new purchases as well as
#: repairs (1-Dec-2026). Decided by the requisition's document type
#: (:func:`is_repair_requisition`) at PR stage and by the PO item category
#: (:func:`is_repair_line`) at PO stage -- two readings of the same fact, which
#: the 24-Nov-2026 cross-tab measured agree on every in-scope 80-series line.
REPAIR = "REPAIR"
NEW_PURCHASE = "NEW_PURCHASE"

LINE_TYPES: tuple[str, ...] = (REPAIR, NEW_PURCHASE)


@dataclass(frozen=True)
class RepairLine:
    """One repair purchase-order line SAP still has open, with its assembled
    lifecycle. Lines SAP has closed, deleted or blocked, lines on a request for
    quotation, and lines received in full are never built -- see
    :func:`load_repair_lines`."""

    # --- identity -------------------------------------------------------
    purchasing_document: str
    item: str
    material_id: str
    plant: str | None
    description: str | None

    # --- the line itself ------------------------------------------------
    ordered_qty: Decimal
    unit: str | None
    net_price: Decimal | None
    item_category: str | None

    pr_number: str | None
    pr_item: str | None

    line_status: str
    """``OPEN`` or ``CLOSED``, SAP's "Delivery completed" flag by another name
    (:func:`is_delivery_completed`). Before 23-Nov-2026 a closed line was never
    built, so this field reads as the answer to a question the register used to
    settle by omission. Every open-only figure now depends on the API's
    ``status`` filter defaulting to open rather than on the line not existing."""

    reservation: str | None
    """``RESB.RSNUM`` of the repair order whose 543 line raised this line's PR,
    via :mod:`app.initiatives.i8.requisitions`. None on a line whose PR no
    reservation names -- every new-buy PR (3 of 6,259 carry one, 26-Oct-2026)
    and any repair raised outside the reservation flow."""

    requisitioner: str | None
    """EKPO.AFNAM -- who asked for it. A code, not a name: no person directory
    was delivered, so it is served as a code the same way an unnamed vendor is.
    Populated on all 1,225 repair lines, 27 distinct values. This is the only
    person-shaped field on a repair line, and W5.3's declaration queue needs it
    for ``requester``."""

    # --- corroboration, LEFT JOINed -------------------------------------
    doc_type: str | None
    corroborated_by_doc_type: bool
    has_po_header: bool
    vendor: str | None
    vendor_name: str | None

    # --- lifecycle timestamps -------------------------------------------
    raised_at: date | None
    """When this line was asked for: its requisition's EBAN.BADAT, set by
    :func:`with_raised_dates`. None where the line was raised from no
    requisition -- a framework-order release, which is dateless rather than old.

    Everything time-shaped on the line is measured from it: ``days_open``,
    ``days_elapsed``, ``aging_bucket`` and the register's raised-date filter. They are recomputed together, so none of them can drift
    onto a different clock.

    NOT the PO's date -- that is ``po_date``, which the lifecycle timeline
    shows as "Repair PO raised"."""

    po_date: date | None
    due_date: date | None
    schedule_lines: int
    dispatched_at: date | None
    """The first 541 on the line; None when none is posted or the 542s have
    reversed them all."""
    dispatched_qty: Decimal
    """The 541s on the vendor side less their 542 reversals."""

    # --- the planned standard, from MARC ---------------------------------
    lead_time_days: int | None
    """MARC.PLIFZ for this material at this plant -- planned delivery time in
    CALENDAR days, PO to received. None where MARC has no row or the value is
    unmaintained. The same field and meaning Initiative 07 uses."""

    # --- derived --------------------------------------------------------
    repair_status: str
    overdue_status: str
    # No lead-time verdict (removed 11-Dec-2026, user). "Beyond lead time" was
    # a second, softer kind of late sitting beside the real one, and the FRS
    # never asked for it -- the FRS audit lists it under "added beyond the
    # FRS". It was also the noisier of the two by a distance: 1,718 of the
    # 1,858 lines it flagged were contract releases with nothing on order.
    # ``lead_time_days`` stays: how long a part normally takes is a neutral
    # fact, and FR-9/FR-10's turnaround analytics will want it.

    qty_under_repair: Decimal
    """The units still out: EKPO.MENGE less what has been received against the
    line (:attr:`received_qty`). A line received in full is not built."""

    days_open: int | None
    """The same clock as ``days_elapsed``: raised to today. The line is open in
    SAP, so it keeps ageing until SAP closes it and it leaves the register."""
    days_elapsed: int | None
    """Raised to today."""

    days_at_vendor: int | None
    """Dispatch (the 541) to today. None when no dispatch is attributable."""
    days_in_current_stage: int | None
    days_remaining: int | None
    aging_bucket: str | None

    # --- the repair PR this line was ordered from (27-Oct-2026) -----------
    pr_requested_on: date | None = None
    """EBAN.BADAT of ``pr_number``/``pr_item``: when the repair was asked for.
    Filled by the snapshot build from the PRs the requisition loader reads
    (:func:`with_requisition_details`); None when the PR was not read, never
    guessed from the PO date."""

    pr_department: str | None = None
    """EBAN.AFNAM of that PR: the 5-digit department code that raised the
    repair, the same code a PR row shows. The queue's requester. A code; the
    name is looked up where it is served."""

    pr_doc_type: str | None = None
    """EBAN.BSART of that PR: the document type the line's TYPE was decided
    from (``is_repair_requisition``). ZMNP is a repair, anything else on an
    80-series part is a new purchase.

    Carried for the export, which names the SAP value rather than the words on
    screen: a spreadsheet is read away from the register, often by somebody
    checking it against SAP, and "Sent for repair" is not a value they can
    search for in ME53N."""

    pr_created_by: str | None = None
    """EBAN.ERNAM of that PR: the SAP user who keyed it in. Filled on all
    13,011 in-scope 80-series PRs (2-Dec-2026), but it is not always a person
    -- 36 distinct values on repair PRs, 71 on new-buy, mixing numbered users
    (6000069) with desk accounts (REP, GINCO, OAR).

    NOT the requester on a repair. The person who wanted the unit raised the
    RESERVATION, and who that was is :attr:`reservation_created_by`
    (RESB.USNAM), sent since SAP's December 2026 transport. This is who typed
    the requisition -- which on a new purchase is usually a desk, not a
    person, and is the only name such a line has."""

    # --- the price's currency (29-Oct-2026) ------------------------------
    currency: str | None = None
    """EKKO.WAERS: the currency :attr:`net_price` is in, ``ZAR`` on every open
    line today. None when the line has no PO header or the header has no
    currency -- then nobody knows, and the price must not be called rand."""

    # --- goods received against the line (4-Nov-2026) ----------------------
    received_qty: Decimal = Decimal(0)
    """MSEG 101 less 102, less 122 plus 123, on this PO line. Above zero only
    on a line received in part: one received in full is not built."""

    # --- repair or new purchase (1-Dec-2026) ------------------------------
    line_type: str = REPAIR
    """``REPAIR`` or ``NEW_PURCHASE``. Defaults to REPAIR because for most of
    this module's life every line was one: the register was built from repair
    PO lines alone, and the default keeps every caller that predates the
    unified register correct without naming it."""

    # --- when the reservation was created (2-Dec-2026) --------------------
    reservation_created_on: date | None = None
    """``RESB.CRDAT`` of the reservation in :attr:`reservation`.

    RKPF-RSDAT for a manual reservation, the maintenance order's creation date
    for an order component -- so it is "created", not a base date, and the
    screen says so. This fills the reservation stage's empty date slot, open
    since 19-Nov-2026: RKPF itself is not in the feed and is not coming, and
    SAP started sending RESB.CRDAT with the 24-Nov-2026 export."""

    # --- who raised that reservation (7-Dec-2026) -------------------------
    reservation_created_by: str | None = None
    """``RESB.USNAM`` of the reservation in :attr:`reservation`: who raised
    it, and so who wanted the unit off the machine.

    The requester a repair line has never been able to name. Empty on a new
    purchase for the same reason :attr:`reservation_created_on` is -- no
    reservation exists to have a user -- which is a fact about the line, not a
    gap in the feed, and the screens have to say the two differently.

    A SAP user ID (``KKUNDERU``, ``5121286``); the name is looked up where it
    is served (:mod:`app.shared.sap_user_names`). The register's Created by."""

    reservation_item: str | None = None
    """``RESB.RSPOS``: the item of :attr:`reservation` that names this line's
    PR, so the screens show RSNUM/RSPOS (8-Dec-2026)."""

    po_created_by: str | None = None
    """``EKKO.ERNAM``: the SAP user who created the purchase order, as the
    code SAP holds (8-Dec-2026). None where the extract has no header for the
    PO -- EKKO starts at 07-Jan-2025."""

    reservation_goods_recipient: str | None = None
    """``RESB.WEMPF`` of the same reservation, as typed: the register's
    Requester (7-Dec-2026). Free text -- a name, a user ID, a role or a place.
    Empty on a new purchase, which has no reservation."""

    @property
    def is_overdue(self) -> bool:
        return self.overdue_status == OVERDUE

    @property
    def key(self) -> tuple[str, str]:
        return (self.purchasing_document, self.item)


# --- Layer 1: identify the repair PO lines --------------------------------

# The candidate pull. Note what is NOT here: any predicate on pstyp.
#
# The optional narrowing below is by plant and material only -- the two
# properties the discovery probe records as HONOURED on PurchaseOrderItemSet
# (Ebeln, Ebelp, Loekz, Matnr, Werks and Banfn are honoured; Pstyp, Menge,
# Netpr and 56 others are not). Pulling with only filters SAP actually applies,
# then filtering the rest client-side, is the same shape the CPI client already
# enforces in app/integrations/sap/filters.py.
_CANDIDATES_SQL = """
select
    p.ebeln, p.ebelp, p.matnr, p.werks, p.pstyp, p.txz01,
    p.menge, p.meins, p.netpr, p.peinh, p.elikz, p.banfn, p.bnfpo, p.erdat, p.loekz,
    p.afnam
from v_ekpo p
where p.ebeln is not null
  and p.ebelp is not null
  -- Cast is required, not decorative: Postgres cannot infer a type for a bare
  -- NULL parameter and refuses the statement with AmbiguousParameter. varchar,
  -- not text: on SQL Server text is the legacy blob type and cannot be
  -- compared with =.
  and (cast(:plant as varchar(4000)) is null or p.werks = cast(:plant as varchar(4000)))
  and (cast(:material as varchar(4000)) is null or p.matnr = cast(:material as varchar(4000)))
"""


def fetch_candidate_lines(
    db: Session,
    *,
    plant: str | None = None,
    material: str | None = None,
    sources: Sources | None = None,
) -> list[Mapping]:
    """Pull PO lines, unfiltered by item category. Deliberately.

    This is the "EKPO pull" the task plan names. It applies only filters that
    survive the round trip to SAP; the repair-PO test happens in Python, in
    :func:`is_repair_line`.

    ``sources`` is a snapshot build's staged copies (``staged.py``): there the
    pull reads a copy already narrowed to repair and 80-series lines -- still
    without a pstyp predicate in this query, and still decided by
    :func:`is_repair_line`.
    """
    return list(
        db.execute(text(reading(_CANDIDATES_SQL, sources)), {"plant": plant, "material": material})
        .mappings()
        .all()
    )


# The requisition pull, for the register built on EBAN (1-Dec-2026). The LIKE
# is the usual loose prefilter (material_number.series_like_patterns) and the
# only narrowing done in SQL, exactly as in the EKPO pull above and in
# acquisitions._REQUISITION_SQL: 80-series detection and the repair/new-purchase
# split are Python predicates that a test can point at.
#
# v_eban already carries every column this needs -- bsart, statu, badat, lfdat,
# ebeln/ebelp, rsnum and afnam were exposed on 27-Oct-2026 for the open repair
# PRs -- so there is no view change behind this.
_REQUISITION_CANDIDATES_SQL = """
select
    banfn, bnfpo, matnr, werks, txz01, menge, meins, badat, lfdat,
    loekz, statu, bsart, ebeln, ebelp, rsnum, afnam, lifnr
from v_eban
where {matnr_like}
"""


def fetch_requisition_candidates(
    db: Session,
    cfg: I8Settings,
    *,
    sources: Sources | None = None,
) -> list[Mapping]:
    """Pull PR lines, unfiltered by document type or deletion. Deliberately.

    The counterpart of :func:`fetch_candidate_lines` for the register built on
    requisitions. What is NOT here is the same list as there: no predicate on
    the document type, none on the deletion flag, none on 80-series beyond the
    loose LIKE. Each of those is a named Python predicate so the rule lives in
    one testable place and the counts reconcile.
    """
    matnr_like, params = like_any("matnr", "pattern", series_like_patterns(cfg))
    with timed_step("register candidates (EBAN)"):
        return list(
            db.execute(
                text(reading(_REQUISITION_CANDIDATES_SQL.format(matnr_like=matnr_like), sources)),
                params,
            )
            .mappings()
            .all()
        )


def is_repair_line(row: Mapping, cfg: I8Settings) -> bool:
    """Whether this PO line is a repair line. THE Pstyp ruling, in one place.

    A single equality test, and it is deliberately a function rather than a
    ``WHERE`` clause: it is the thing that must not migrate into an OData
    ``$filter`` at cutover, and a function is something a test can point at.
    """
    return row["pstyp"] == cfg.repair_item_category


#: What a register line is doing, once the register holds requisitions and not
#: only the repair PO lines SAP still has open (1-Dec-2026). Four values, and
#: deliberately not five: "deleted in SAP" is not a state a line is shown in,
#: it is a reason a line is left out (ruled 1-Dec-2026), and it is counted in
#: RegisterStats like every other exclusion.
PR_RAISED = "PR_RAISED"
RFQ_RAISED = "RFQ_RAISED"
ORDERED_OPEN = "ORDERED_OPEN"
ORDERED_RECEIVED = "ORDERED_RECEIVED"

REQUISITION_STATUSES: tuple[str, ...] = (PR_RAISED, RFQ_RAISED, ORDERED_OPEN, ORDERED_RECEIVED)


def requisition_status(row: Mapping, po_line: Mapping | None, cfg: I8Settings) -> str:
    """Where a requisition line has got to: one of :data:`REQUISITION_STATUSES`.

    ``po_line`` is the ``v_ekpo`` row the requisition became, or None when it
    has not become one. A requisition that names a PO SAP no longer holds is
    treated as not ordered -- the register describes what SAP has now, not what
    it once had.

    **"Ordered -- received" is SAP's "Delivery completed" flag and nothing
    else**, exactly as :func:`is_delivery_completed` has decided open since
    19-Oct-2026. Goods receipts are not read here either: the register said
    ~732 lines were open where SAP counted ~106 the last time it decided from
    receipts. The word on screen changes from "open" to "received" but the rule
    underneath is the one that passed UAT.
    """
    if po_line is None:
        return RFQ_RAISED if row["statu"] == cfg.requisition_rfq_status else PR_RAISED
    return ORDERED_RECEIVED if is_delivery_completed(po_line, cfg) else ORDERED_OPEN


def is_repair_requisition(row: Mapping, cfg: I8Settings) -> bool:
    """Whether this PR line asks for a repair. THE Bsart ruling, in one place.

    SAP team, 30-Nov-2026: on an 80-series material the requisition's document
    type decides -- ZMNP means "send this unit out for repair", and every other
    type means "buy a new one". RESB cannot identify a repairable and direct
    POs are not created, so this is the whole rule at requisition stage.

    The companion to :func:`is_repair_line`, one stage earlier. Item category
    gates a PO line; this gates the requisition that line was raised from, and
    unlike item category it still answers for a requisition that has no PO at
    all. ``EBAN.PSTYP`` is empty on every in-scope 80-series PR row and is not
    in SAP's projection, so nothing else at this stage could answer.

    **It does not stand alone: the caller must have narrowed to 80-series
    first.** ZMNP is a maintenance requisition type and covers service lines
    too. Those carry no material number, so the 80-series filter removes them
    -- but a caller that forgets it will count them. Measured on the
    24-Nov-2026 production export, with the filter applied: ZMNP and item
    category 3 select exactly the same 5,852 PO lines, zero crossovers in
    either direction.
    """
    return row["bsart"] == cfg.repair_pr_doc_type


def is_new_purchase_po_line(row: Mapping, cfg: I8Settings) -> bool:
    """Whether this PO line buys a new unit. The mirror of :func:`is_repair_line`.

    **It tests the material as well as the item category, and that is not
    symmetry for its own sake.** Item category 3 occurs only on 80-series parts
    -- measured across 62,000+ other lines, which is what made it a safe gate
    on its own. Item category 0 is the ordinary standard purchase line and
    occurs on everything SAP buys, so without the series test this gate would
    pull the whole purchasing history into the register.

    The same predicate as ``acquisitions.is_new_purchase_line`` minus the
    deletion test, which the register's pipeline applies separately so that a
    deleted line is counted as deleted rather than silently skipped here.
    """
    return row["pstyp"] == cfg.new_purchase_item_category and is_eighty_series(row["matnr"], cfg)


def is_deleted_line(row: Mapping, cfg: I8Settings) -> bool:
    """Whether SAP has deleted this PO line (EKPO.LOEKZ).

    A deleted line is not a repair anybody is waiting on. Left in, all 44 in
    the July extract read as open, most of them as overdue, and each raised a
    missing-attestation exception for a repair that was cancelled.
    """
    return row["loekz"] == cfg.po_deleted_indicator


def is_delivery_completed(row: Mapping, cfg: I8Settings) -> bool:
    """Whether SAP has closed this PO line: "Delivery completed" (EKPO.ELIKZ).

    THE open/closed ruling of 19-Oct-2026, in one place. A ticked line is
    closed whatever was received against it, as SAP's own open-PO count reads
    it -- see the module docstring. In Python rather than the query for the
    same reason :func:`is_repair_line` is.
    """
    return row["elikz"] == cfg.delivery_completed_indicator


def is_blocked_line(row: Mapping, cfg: I8Settings) -> bool:
    """Whether SAP has blocked this PO line (EKPO.LOEKZ, the blocked value).

    Left out of the register since 19-Oct-2026, as SAP's open-PO count leaves
    it out. Blocked is not cancelled: a line released again comes back in on
    the next snapshot.
    """
    return row["loekz"] == cfg.po_blocked_indicator


def is_rfq_line(header: Mapping | None, cfg: I8Settings) -> bool:
    """Whether this line is on a request for quotation (EKKO.BSART), not an order.

    Takes the header, not the line: the document type lives on EKKO. A line
    with no header is not called an RFQ -- see the module docstring.
    """
    return header is not None and header["bsart"] == cfg.rfq_doc_type


def unit_net_price(row: Mapping) -> Decimal | None:
    """EKPO.NETPR for ONE unit: the net price divided by its price unit.

    SAP quotes a PO line's price per ``PEINH`` units, not per one. MBEW's side
    of every comparison has always been divided (``new_item_price.unit_price``)
    and this side had not been, so a line priced per 10 read as ten times too
    dear against the new price.

    PEINH is 1 on 5,872 of 5,874 in-scope 80-series repair PO lines
    (2-Dec-2026), so this changes almost nothing today. The two it does change
    were wrong, and the asymmetry was a trap for whoever prices something per
    100 later.

    A missing or non-positive price unit means the row cannot say what the
    price is FOR, so the price is not reported rather than guessed at 1 --
    the same rule :func:`new_item_price.unit_price` applies to MBEW.
    """
    price = row["netpr"]
    if price is None:
        return None
    per = row.get("peinh")
    if per is None or per <= 0:
        return None
    return price / per


def is_placeholder_price(net_price: Decimal | None, cfg: I8Settings) -> bool:
    """Whether the line's net price is a placeholder rather than a cost: above
    zero and at or below ``I8_REPAIR_COST_TOKEN_MAX`` (R1.00).

    The same token values MBEW holds (see ``I8_NEW_ITEM_PRICE_TOKEN_MAX``), on
    the PO: 16 of the 104 open repair lines carried a NETPR of 1.00 on
    29-Oct-2026, a pump and a man-winder cage among them. Served as a cost,
    "R 1" would read as a repair that costs nothing.
    """
    return net_price is not None and 0 < net_price <= cfg.repair_cost_token_max


def repair_cost(net_price: Decimal | None, cfg: I8Settings) -> Decimal | None:
    """The line's net price as a repair cost, or None when it is not one: no
    price, a zero, or a placeholder (:func:`is_placeholder_price`). In the
    line's own currency, :attr:`RepairLine.currency` -- never converted."""
    if net_price is None or net_price <= 0 or is_placeholder_price(net_price, cfg):
        return None
    return net_price


# --- Layer 2: assemble the lifecycle per line -----------------------------

_SCHEDULE_SQL = """
-- Earliest promised date per line. Measured: every repair item that has
-- schedule lines has exactly one, so min() is unambiguous today. It is still
-- min() so that a second schedule line in a later extract resolves to the
-- earliest promise rather than an arbitrary row.
select ebeln, ebelp, min(eindt) as due_date, count(*) as schedule_lines
from v_eket
where ebeln in :documents
group by ebeln, ebelp
"""

_MOVEMENTS_SQL = """
-- The goods movements on each repair PO line, one row per line.
--
-- Dispatch to the vendor: MSEG 541, vendor-stock side only, less the 542s that
-- reversed one (4-Nov-2026). sobkz = 'O' picks one of the two rows every 541
-- and 542 posts, so quantities are not doubled. ebelp is already NULL in the
-- view where the raw column held '0', and those movements are excluded here
-- rather than attached to a guessed line: 132 of the 710 dispatches on
-- 80-series materials carry no PO item, and inventing a link for them would
-- corrupt per-line aging.
--
-- Received (4-Nov-2026): 101 less 102, less 122 (back to the vendor) plus 123.
-- One row per receipt, on any special stock, so nothing is filtered by sobkz.
--
-- Only the receipts that NAME A VENDOR count (11-Dec-2026). A closed repair
-- line carries TWO 101 documents, same day, consecutive numbers: one naming
-- the vendor (beside the 543 that consumes the faulty unit from vendor stock
-- -- the real goods receipt against the PO) and one naming nobody. Counting
-- both doubled every completed repair: 3,076 of the 3,084 over-received lines
-- were EXACTLY 2x ordered, and all 3,084 were closed repairs. With the vendor
-- test, repair lines over-receiving fall from 3,168 to 183, and 4,331 of
-- 4,517 land exactly on the ordered quantity.
--
-- Safe on the new-purchase half: every 101 there names a vendor, so not one
-- line loses its receipt and the exact-match count is identical either way
-- (4,146 of 4,267). On open lines it moves 4 lines, 4 units in total.
select
    ebeln,
    ebelp,
    min(case when bwart = :dispatch and sobkz = :vendor_stock then budat end) as first_dispatch,
    max(case when bwart = :dispatch and sobkz = :vendor_stock then budat end) as last_dispatch,
    sum(case when bwart = :dispatch and sobkz = :vendor_stock then menge else 0 end)
      - sum(case when bwart = :dispatch_reversal and sobkz = :vendor_stock then menge else 0 end) as qty,
    sum(case when bwart = :dispatch and sobkz = :vendor_stock then 1 else 0 end) as postings,
    sum(case when bwart = :receipt and lifnr is not null and lifnr <> '' then menge else 0 end)
      - sum(case when bwart = :receipt_reversal and lifnr is not null and lifnr <> '' then menge else 0 end)
      - sum(case when bwart = :return_to_vendor then menge else 0 end)
      + sum(case when bwart = :return_reversal then menge else 0 end) as received
from v_mseg
where ebeln in :documents
  and ebelp is not null
  and bwart in (:dispatch, :dispatch_reversal, :receipt, :receipt_reversal, :return_to_vendor, :return_reversal)
group by ebeln, ebelp
"""


def movement_params(cfg: I8Settings) -> dict[str, str]:
    """The movement types :data:`_MOVEMENTS_SQL` reads, from the settings."""
    return {
        "dispatch": cfg.dispatch_movement_type,
        "dispatch_reversal": cfg.dispatch_reversal_movement_type,
        "vendor_stock": cfg.vendor_special_stock,
        "receipt": cfg.receipt_movement_type,
        "receipt_reversal": cfg.receipt_reversal_movement_type,
        "return_to_vendor": cfg.return_to_vendor_movement_type,
        "return_reversal": cfg.return_to_vendor_reversal_movement_type,
    }


# On SQL Server the movements query reads a staged copy of MSEG, not v_mseg.
#
# Straight from the view it ran past the 120 s statement limit on all 12 build
# attempts on the nonprod Azure SQL on 28-Sep, one of them with nothing else
# running, so the Repairable Spares pages never loaded. Filtered on ebeln, the
# query makes SQL Server compute sap_key(purchase_order) for every one of
# MSEG's ~233k rows before it can discard any, and -- the likely reason it is
# so slow -- SQL Server does not inline a scalar function whose result the
# query groups by, so that is ~233k separate function calls. The staged copy
# holds only the rows with a PO item and one of the movement types read,
# fetched with the cheap predicates and no GROUP BY (the shape PR #40's staged
# universe query runs in). The query above then runs over that table unchanged,
# so its rules stay in one place. Postgres reads v_mseg directly; it has none of
# this cost.
_MOVEMENTS_STAGE_COLUMNS = "ebeln, ebelp, budat, menge, bwart, sobkz, lifnr"
_MOVEMENTS_STAGE_FILTER = (
    "ebelp is not null and bwart in "
    "(:dispatch, :dispatch_reversal, :receipt, :receipt_reversal, :return_to_vendor, :return_reversal)"
)
_MOVEMENTS_STAGE_TABLE = "#i8_mseg_lines"


def fetch_line_movements(
    db: Session,
    documents: Sequence[str],
    params: Mapping[str, str],
    *,
    source: str = "v_mseg",
) -> list[Mapping]:
    """Each line's dispatches and receipts for ``documents`` (:data:`_MOVEMENTS_SQL`),
    staged through a temp table on SQL Server. ``params`` is :func:`movement_params`."""
    if db.get_bind().dialect.name != MSSQL:
        return fetch_in_chunks(db, _MOVEMENTS_SQL.replace("v_mseg", source), "documents", documents, params)

    table, columns = _MOVEMENTS_STAGE_TABLE, _MOVEMENTS_STAGE_COLUMNS
    db.execute(text(f"drop table if exists {table}"))
    # Created without bind parameters, as in universe.fetch_universe_candidates:
    # a parameterised statement runs in sp_executesql, which drops any temp
    # table it creates when it returns.
    db.execute(text(f"select {columns} into {table} from {source} where 1 = 0"))
    db.execute(
        text(f"insert into {table} select {columns} from {source} where {_MOVEMENTS_STAGE_FILTER}"),
        params,
    )
    rows = fetch_in_chunks(db, _MOVEMENTS_SQL.replace("v_mseg", table), "documents", documents, params)
    db.execute(text(f"drop table {table}"))
    return rows


_HEADER_SQL = """
-- LEFT JOINed, never an inner join. 455 of 1,225 repair lines have no row here.
--
-- AEDAT (created on), NOT BEDAT (document date). Both are in this extract, and
-- the register used BEDAT until 21-Sep. **BEDAT is not exposed by CPI** -- it is
-- absent from the OData projection, and Initiative 07 already anchors on AEDAT
-- for exactly that reason (see its model guide: "Release date: EKKO-AEDAT
-- (interim proxy -- EKKO-BEDAT is not exposed)"). Reading a column that
-- disappears at cutover is a bug with a date on it, and two initiatives
-- anchoring on different columns would report different ages for one PO line.
--
-- WAERS: the currency EKPO.NETPR is in. A PO is priced in the vendor's
-- currency, not always the rand: plants 1300 and 1500 carry USD, EUR, INR and
-- NAD lines (15-Oct-2026 export), and one repair line was priced in USD.
select ebeln, bsart, lifnr, aedat, waers, ernam
from v_ekko
where ebeln in :documents
"""

_VENDOR_SQL = "select lifnr, name1 from v_lfa1 where lifnr is not null"

_LEAD_TIME_SQL = """
-- Planned delivery time per material + plant: MARC.PLIFZ, in calendar days,
-- measured PO to received.
--
-- Keyed on BOTH material and plant, not material alone. MARC is a plant-level
-- master and the same part can carry a different planned time at each site, so
-- collapsing to the material would quietly apply Black Mountain's number to
-- Gamsberg.
--
-- max() because MARC is one row per material+plant -- the same aggregate the
-- universe query uses for MINBE and DISMM, and for the same reason: it picks
-- that single value without the query having to assert uniqueness.
--
-- KNOWN COVERAGE GAP, and it is in the delivery, not here: the July MARC
-- extract has ZERO rows for Gamsberg (1500) -- see app/seed/manifest.py.
-- Both in-scope plants carry repair lines, so every Gamsberg repair line
-- resolves to NO_LEAD_TIME until a MARC
-- extract covering 1500 arrives. The register reports that as a count rather
-- than absorbing it.
select matnr, werks, max(plifz) as plifz
from v_marc
where matnr in :materials
  and werks is not null
group by matnr, werks
"""


def _evidence(
    db: Session,
    documents: Sequence[str],
    materials: Sequence[str],
    cfg: I8Settings,
    sources: Sources | None = None,
) -> tuple[dict, dict, dict, dict, dict]:
    """Fetch every lifecycle source for the identified repair documents.

    Keyed lookups built once, rather than a query per line: a query per line
    per source is thousands of round trips, and the register is served on
    request.

    No EKBE since 19-Oct-2026: whether a line is open is SAP's "Delivery
    completed" flag, read off the EKPO row itself. The receipts in MSEG are
    read with the dispatches (4-Nov-2026), only to leave out a line received in
    full.

    ``materials`` is separate from ``documents`` because the lead time belongs
    to the material + plant, not to the purchase order -- MARC knows nothing
    about EBELN.
    """
    documents = list(documents)
    materials = list(materials)

    # Every query below groups by the column it filters on, so each chunk's
    # rows are complete on their own and concatenating them is exact.
    #
    # Each is timed in the log: on Azure SQL one of them outran the statement
    # limit on every build, and the log is the only place that is visible.
    with timed_step("schedule lines (EKET)"):
        schedules = {
            (r["ebeln"], r["ebelp"]): r
            for r in fetch_in_chunks(db, reading(_SCHEDULE_SQL, sources), "documents", documents)
        }
    with timed_step("dispatches and receipts (MSEG)"):
        dispatches = {
            (r["ebeln"], r["ebelp"]): r
            for r in fetch_line_movements(
                db, documents, movement_params(cfg), source=reading("v_mseg", sources)
            )
        }
    with timed_step("PO headers (EKKO)"):
        headers = {r["ebeln"]: r for r in fetch_in_chunks(db, reading(_HEADER_SQL, sources), "documents", documents)}
    with timed_step("vendor names (LFA1)"):
        vendors = {r["lifnr"]: r["name1"] for r in db.execute(text(reading(_VENDOR_SQL, sources))).mappings()}
    with timed_step("lead times (MARC)"):
        lead_times = {
            (r["matnr"], r["werks"]): r["plifz"]
            for r in fetch_in_chunks(db, reading(_LEAD_TIME_SQL, sources), "materials", materials)
        }
    return schedules, dispatches, headers, vendors, lead_times


@contextmanager
def timed_step(step: str) -> Iterator[None]:
    """Log how long one step of the snapshot build took."""
    started = time.monotonic()
    yield
    logger.info("I08 snapshot: %s in %.1fs", step, time.monotonic() - started)


def repair_status(*, dispatched_at: date | None) -> str:
    """Where this open line sits in its lifecycle: At Vendor once a dispatch
    (the 541) is attributable to it, PO Issued until then.

    Nothing later. The line is open in SAP or it would not be here -- see
    :func:`is_delivery_completed`, which replaced reading goods receipts on
    19-Oct-2026.
    """
    return AT_VENDOR if dispatched_at is not None else PO_ISSUED


def is_fully_received(ordered_qty: Decimal, received_qty: Decimal) -> bool:
    """Whether everything ordered on the line has come back (ruled 4-Nov-2026).

    Such a line is left out of the register even while SAP has not ticked
    "Delivery completed" on it: the unit is back on the shelf, counted in stock,
    and no longer out for repair. A line with nothing ordered is never called
    received -- there is nothing to measure it against.
    """
    return ordered_qty > 0 and received_qty >= ordered_qty


def _lead_time_days(plifz) -> int | None:
    """MARC.PLIFZ as whole days, or None when it is not maintained.

    ``sap_num`` gives a Decimal, and PLIFZ arrives as 0 far more often than it
    arrives as a real number -- blank on every non-stock and service-type
    material. Zero is folded into None here, at the boundary, so no rule
    downstream has to remember that "no days" means "nobody told us".
    """
    if plifz is None:
        return None
    days = int(plifz)
    return days if days > 0 else None


def _build_line(
    row: Mapping,
    *,
    schedule: Mapping | None,
    dispatch: Mapping | None,
    header: Mapping | None,
    vendor_names: Mapping[str, str],
    lead_time: int | None,
    today: date,
    cfg: I8Settings,
    line_type: str = REPAIR,
) -> RepairLine:
    ordered_qty = row["menge"] if row["menge"] is not None else ZERO
    line_status = CLOSED if is_delivery_completed(row, cfg) else OPEN

    # The 541s less their 542s: a dispatch SAP reversed in full does not put
    # the line at the vendor (4-Nov-2026).
    dispatched_qty = dispatch["qty"] if dispatch and dispatch["qty"] else ZERO
    dispatched_at = dispatch["first_dispatch"] if dispatch and dispatched_qty > 0 else None
    received_qty = max(dispatch["received"] or ZERO, ZERO) if dispatch else ZERO

    due_date = schedule["due_date"] if schedule else None
    schedule_lines = int(schedule["schedule_lines"]) if schedule else 0

    doc_type = header["bsart"] if header else None
    vendor = header["lifnr"] if header else None
    po_date = header["aedat"] if header else None
    currency = header["waers"] if header else None
    # EKKO.ERNAM (8-Dec-2026). .get: a header row from before the column.
    po_created_by = header.get("ernam") if header else None

    # The PO header's date, as a starting value only: with_raised_dates
    # replaces it with the requisition's date once the PRs have been read.
    #
    # It used to read `row["erdat"] or po_date` with a comment claiming ERDAT
    # is populated on every repair line. It is not populated on ANY of them --
    # SAP does not send it, it is not among raw_ekpo's 20 columns, and the view
    # serves it null on all 543,308 rows (checked 11-Dec-2026). So this was
    # always the header date, which on a framework order is the contract.
    raised_at = po_date

    # The stage clock: time since whatever most recently happened to this line.
    stage_started = max(
        (d for d in (raised_at, dispatched_at) if d is not None),
        default=None,
    )

    # The repair clock, behind days open, the aging band and the lead-time
    # check alike. Raised to today: the line is open in SAP until it leaves
    # the register.
    elapsed = elapsed_days(raised_at=raised_at, today=today)

    return RepairLine(
        purchasing_document=row["ebeln"],
        item=row["ebelp"],
        material_id=row["matnr"],
        plant=row["werks"],
        description=row["txz01"],
        ordered_qty=ordered_qty,
        unit=row["meins"],
        net_price=unit_net_price(row),
        currency=currency,
        item_category=row["pstyp"],
        pr_number=row["banfn"],
        pr_item=row["bnfpo"],
        line_type=line_type,
        line_status=line_status,
        # Filled in by load_repair_lines once the requisitions are keyed by
        # PR; _build_line sees one row and has no reservation to read.
        reservation=None,
        requisitioner=row["afnam"],
        doc_type=doc_type,
        corroborated_by_doc_type=doc_type == cfg.repair_doc_type,
        has_po_header=header is not None,
        vendor=vendor,
        vendor_name=vendor_names.get(vendor) if vendor else None,
        raised_at=raised_at,
        po_date=po_date,
        po_created_by=po_created_by,
        due_date=due_date,
        schedule_lines=schedule_lines,
        dispatched_at=dispatched_at,
        dispatched_qty=max(dispatched_qty, ZERO),
        received_qty=received_qty,
        repair_status=repair_status(dispatched_at=dispatched_at),
        overdue_status=overdue_state(
            due_date=due_date,
            today=today,
            grace_days=cfg.overdue_grace_days,
        ),
        lead_time_days=lead_time,
        days_elapsed=elapsed,
        # What is still to come. ZERO on a closed line, whatever the receipts
        # say (user, 11-Dec-2026): SAP's "Delivery completed" means nothing
        # more is expected, so nothing is outstanding. 826 closed lines carried
        # a leftover here because no goods receipt was ever posted against
        # them -- 1,219 units that read as "still out" on lines SAP shut years
        # ago. Those units are not lost from the screen: ``received_qty`` is
        # served beside this now, so a closed line with nothing received shows
        # "Ordered 1, Received 0, Outstanding 0" and says so plainly.
        qty_under_repair=ZERO if line_status == CLOSED else max(ordered_qty - received_qty, ZERO),
        days_open=elapsed,
        days_at_vendor=days_between(dispatched_at, today),
        days_in_current_stage=days_between(stage_started, today),
        days_remaining=days_remaining(due_date, today),
        # Banded on days open, so the register's aging filter agrees with the
        # column beside it.
        aging_bucket=aging_bucket(elapsed, cfg.aging_band_boundaries_list),
    )


# --- The register ---------------------------------------------------------


@dataclass(frozen=True)
class RegisterStats:
    """Counts worth reporting with the register, and the data-quality gaps.

    Every field defaults to zero so the empty register is a valid value rather
    than a special case with a positional argument list to keep in step.

    Every line counted here is open in SAP. The ``excluded_*`` figures say how
    many repair lines SAP has deleted, closed or blocked, holds on a request for
    quotation, or has received in full without closing, so the total
    reconciles with a raw EKPO count and with SAP's own open-PO list.
    """

    total_lines: int = 0
    open_lines: int = 0
    """The lines SAP still has open. Was the same number as ``total_lines``
    until 23-Nov-2026, when closed lines started being listed; it is the figure
    the screens quote, so it keeps its old meaning and they keep theirs."""

    overdue_lines: int = 0
    """Overdue lines among the OPEN ones. A closed line cannot be late: its
    promised date is behind it because the repair finished, so counting it
    would turn every historical line into a breach -- 5,062 of them against 24
    on the 23-Nov production copy."""

    no_due_date_lines: int = 0
    """Lines with no promised date -- the NO_DUE_DATE queue."""

    lines_with_lead_time: int = 0
    """Lines whose material+plant has a usable MARC.PLIFZ.

    Reported rather than assumed, because the July MARC extract has no
    Gamsberg (1500) rows and every repair line there therefore has
    no planned delivery time at all. A lead-time breach count means nothing
    without the population it was measured over.
    """

    lines_on_eighty_series: int = 0
    lines_with_po_header: int = 0
    lines_corroborated_by_doc_type: int = 0

    lines_with_dispatch: int = 0
    """Lines a dispatch (the 541, less its 542s) is attributable to -- the At
    Vendor ones. Few: stores post most 541s on the day of the goods receipt, so
    a dispatch usually appears only as the unit comes back, and a line received
    in full is not counted at all (4-Nov-2026)."""

    distinct_materials: int = 0
    distinct_vendors: int = 0
    vendors_resolved_to_a_name: int = 0
    candidates_scanned: int = 0

    excluded_deleted_lines: int = 0
    """Repair lines SAP has deleted (EKPO.LOEKZ), left out of every figure above."""

    excluded_delivery_completed_lines: int = 0
    """Repair lines SAP has closed -- "Delivery completed", EKPO.ELIKZ -- left
    out of every figure above, whatever was received against them. Every repair
    ever finished is here: 4,965 on the 15-Oct data, 640 of them closed with
    nothing received. A line both deleted and closed counts as deleted."""

    excluded_blocked_lines: int = 0
    """Repair lines SAP has blocked (EKPO.LOEKZ), left out of every figure
    above. Counted only when not already deleted or closed: 68 on the 15-Oct
    data."""

    excluded_rfq_lines: int = 0
    """Item-category-3 lines on a request for quotation (EKKO.BSART), left out
    of every figure above: an RFQ orders nothing. Counted only when not already
    deleted, closed or blocked: 1 on the 15-Oct data."""

    excluded_received_lines: int = 0
    """Repair lines received in full (MSEG 101 less 102 and 122) that SAP has
    not closed yet -- "Delivery completed" not ticked -- left out of every figure
    above (4-Nov-2026). Counted last, after the four exclusions above."""

    # --- open repair PRs with no PO yet (requisitions.py, 27-Oct-2026) ---
    #
    # Not in any figure above: those count PO lines only. Filled by the
    # snapshot build from requisitions.RequestStats, whether or not the PRs are
    # served (I8_REPAIR_REQUESTS_ENABLED). Each excluded PR is counted once,
    # under the first of these it fails, in this order.

    open_repair_requests: int = 0
    """Repair PRs still open with no PO yet: 108 on the 15-Oct data."""

    requisitions_excluded_deleted: int = 0
    """Repair PRs SAP has deleted (EBAN.LOEKZ)."""

    requisitions_excluded_live_po: int = 0
    """Repair PRs a live PO line points back to -- these are in the register
    as PO lines once open, or were closed there."""

    requisitions_excluded_reservation_closed: int = 0
    """Repair PRs whose repair-order lines are all deleted or final-issued."""


def combine_register_stats(
    repair: RegisterStats,
    purchase: RegisterStats,
    *,
    lines: Sequence[RepairLine],
) -> RegisterStats:
    """One set of counts over both halves of the unified register.

    The screen's caption is read as describing the table under it, so a figure
    taken from the repair half alone is simply wrong once purchases are listed:
    before this, the header said "40 open repair lines" above 11,562 rows, and
    1,662 deleted new-purchase lines were dropped and counted nowhere.

    Two fields are NOT summed, and both would be wrong if they were:

    * ``candidates_scanned`` is the same EKPO pull read twice, once per gate.
      Added together it would claim the build scanned the table twice.
    * the distinct counts overlap -- a material can have a repair line and a
      purchase line -- so they are recomputed over the combined rows rather
      than added.
    """
    vendors = {line.vendor for line in lines if line.vendor}
    return replace(
        repair,
        total_lines=repair.total_lines + purchase.total_lines,
        open_lines=repair.open_lines + purchase.open_lines,
        overdue_lines=repair.overdue_lines + purchase.overdue_lines,
        no_due_date_lines=repair.no_due_date_lines + purchase.no_due_date_lines,
        lines_with_lead_time=repair.lines_with_lead_time + purchase.lines_with_lead_time,
        lines_on_eighty_series=repair.lines_on_eighty_series + purchase.lines_on_eighty_series,
        lines_with_po_header=repair.lines_with_po_header + purchase.lines_with_po_header,
        lines_corroborated_by_doc_type=(
            repair.lines_corroborated_by_doc_type + purchase.lines_corroborated_by_doc_type
        ),
        lines_with_dispatch=repair.lines_with_dispatch + purchase.lines_with_dispatch,
        excluded_deleted_lines=repair.excluded_deleted_lines + purchase.excluded_deleted_lines,
        excluded_delivery_completed_lines=(
            repair.excluded_delivery_completed_lines + purchase.excluded_delivery_completed_lines
        ),
        excluded_blocked_lines=repair.excluded_blocked_lines + purchase.excluded_blocked_lines,
        excluded_rfq_lines=repair.excluded_rfq_lines + purchase.excluded_rfq_lines,
        excluded_received_lines=repair.excluded_received_lines + purchase.excluded_received_lines,
        # Recomputed, not added.
        distinct_materials=len({line.material_id for line in lines}),
        distinct_vendors=len(vendors),
        vendors_resolved_to_a_name=len(
            {line.vendor for line in lines if line.vendor and line.vendor_name}
        ),
    )


def load_repair_lines(
    db: Session,
    cfg: I8Settings | None = None,
    *,
    today: date | None = None,
    plant: str | None = None,
    material: str | None = None,
    candidates: Sequence[Mapping] | None = None,
    sources: Sources | None = None,
    line_type: str = REPAIR,
) -> tuple[list[RepairLine], RegisterStats]:
    """Build the register. Layers 1 and 2, then the Layer 3 arithmetic.

    Returns the repair lines SAP still has open, and only those: a line SAP has
    deleted, closed ("Delivery completed") or blocked, one on a request for
    quotation, or one received in full (4-Nov-2026), is counted in the stats
    and never built. Every screen that reads
    the register -- declarations, exceptions, the assistant -- therefore sees
    open order lines only.

    ``candidates`` lets a caller that already holds the EKPO pull pass it in,
    so the snapshot reads the 82,718 rows once for both the register and the
    new-acquisition check rather than twice.

    ``sources`` is a snapshot build's staged copies (``staged.py``). There the
    candidates are already narrowed, so ``candidates_scanned`` is the count the
    staging took over the unfiltered EKPO, not ``len(candidates)``.
    """
    cfg = cfg or get_i8_settings()
    today = today or cfg.reference_date_value or date.today()

    if candidates is None:
        candidates = fetch_candidate_lines(db, plant=plant, material=material, sources=sources)
    scanned = (
        sources.candidates_scanned
        if sources is not None and sources.candidates_scanned is not None
        else len(candidates)
    )

    # Layer 1. The Pstyp ruling: in Python, over rows already fetched. Then
    # what SAP has deleted or blocked, in the same place and for the same
    # reason. In that order, so a line is counted under the first that applies.
    #
    # "Delivery completed" NO LONGER REMOVES A LINE (23-Nov-2026). The register
    # lists closed lines too, and each line carries :attr:`RepairLine.line_status`
    # saying which it is. What protects every open-only figure -- the Overview's
    # tiles above all, which passed UAT on the ELIKZ rule -- is that the API
    # filters to open by DEFAULT: see ``status`` in app/api/i8/router.py. A
    # caller that says nothing still sees exactly what it saw before.
    # Which half of the register is being built. REPAIR is the gate this module
    # has always used and the default, so every existing caller is unchanged;
    # NEW_PURCHASE builds the other half of the unified register (1-Dec-2026).
    # Everything after the gate is identical either way -- deleted, blocked, on
    # an RFQ and received-in-full mean the same thing for a purchase as for a
    # repair -- which is why this is a parameter and not a second pipeline.
    gate = is_repair_line if line_type == REPAIR else is_new_purchase_po_line
    repair_candidates = [row for row in candidates if gate(row, cfg)]
    live = [row for row in repair_candidates if not is_deleted_line(row, cfg)]
    repair_rows = [row for row in live if not is_blocked_line(row, cfg)]
    excluded = {
        "candidates_scanned": scanned,
        "excluded_deleted_lines": len(repair_candidates) - len(live),
        # Set once the register is built, below: it now counts the closed
        # lines the register HOLDS, so it cannot be taken here, before the
        # rows that are dropped for other reasons have gone.
        "excluded_delivery_completed_lines": 0,
        "excluded_blocked_lines": len(live) - len(repair_rows),
    }

    if not repair_rows:
        return [], RegisterStats(**excluded)

    documents = sorted({row["ebeln"] for row in repair_rows})
    materials = sorted({row["matnr"] for row in repair_rows if row["matnr"]})
    schedules, dispatches, headers, vendor_names, lead_times = _evidence(
        db, documents, materials, cfg, sources
    )

    # Requests for quotation. The one test that needs the header, so it runs
    # once the header is here rather than with the three above -- and so it is
    # counted last: an RFQ SAP has deleted, closed or blocked is counted as that.
    order_rows = [row for row in repair_rows if not is_rfq_line(headers.get(row["ebeln"]), cfg)]
    excluded["excluded_rfq_lines"] = len(repair_rows) - len(order_rows)

    built = [
        _build_line(
            row,
            schedule=schedules.get((row["ebeln"], row["ebelp"])),
            dispatch=dispatches.get((row["ebeln"], row["ebelp"])),
            header=headers.get(row["ebeln"]),
            vendor_names=vendor_names,
            lead_time=_lead_time_days(lead_times.get((row["matnr"], row["werks"]))),
            today=today,
            cfg=cfg,
            line_type=line_type,
        )
        for row in order_rows
    ]
    # Received in full but not closed in SAP: back on the shelf, not out for
    # repair (ruled 4-Nov-2026). Counted last, so a line SAP has also closed,
    # deleted or blocked is counted as that.
    # OPEN lines only (23-Nov-2026). The 4-Nov ruling is about a line SAP has
    # NOT closed -- its name says so -- where full receipt means the part is
    # back on the shelf rather than out for repair. A closed line is finished,
    # and full receipt is the ordinary way a repair finishes: applying the
    # test to closed lines would drop almost every one of them and quietly
    # undo listing them at all.
    lines = [
        line
        for line in built
        if line.line_status == CLOSED
        or not is_fully_received(line.ordered_qty, line.received_qty)
    ]
    excluded["excluded_received_lines"] = len(built) - len(lines)
    # The closed lines the register holds. Taken here, over the rows that
    # survived every drop, so it never double-counts a line already counted as
    # deleted, blocked or an RFQ -- the exclusion counts stay a partition, and
    # this one reads as total_lines - open_lines.
    excluded["excluded_delivery_completed_lines"] = sum(
        1 for line in lines if line.line_status == CLOSED
    )

    vendors = {line.vendor for line in lines if line.vendor}
    # Since 23-Nov-2026 total_lines and open_lines are no longer the same
    # number: closed lines are built. ``open_lines`` keeps its old meaning,
    # which is what the Overview and the UAT notes rest on.
    #
    # The three "how is it going" counts below are taken over the OPEN lines
    # for the same reason: lateness is a question about work still in flight.
    # Measured on the 23-Nov production copy, counting closed lines too turned
    # 24 overdue into 5,062 -- not a worse number, a different question.
    open_rows = [line for line in lines if line.line_status == OPEN]
    stats = RegisterStats(
        total_lines=len(lines),
        open_lines=len(open_rows),
        overdue_lines=sum(1 for line in open_rows if line.is_overdue),
        no_due_date_lines=sum(
            1 for line in open_rows if line.overdue_status == "NO_DUE_DATE"
        ),
        lines_with_lead_time=sum(1 for line in lines if line.lead_time_days),
        # Measured, not assumed: this is how the register proves the two
        # signals agree rather than taking it on trust.
        lines_on_eighty_series=sum(
            1 for line in lines if is_eighty_series(line.material_id, cfg)
        ),
        lines_with_po_header=sum(1 for line in lines if line.has_po_header),
        lines_corroborated_by_doc_type=sum(
            1 for line in lines if line.corroborated_by_doc_type
        ),
        lines_with_dispatch=sum(1 for line in lines if line.dispatched_at),
        distinct_materials=len({line.material_id for line in lines}),
        distinct_vendors=len(vendors),
        vendors_resolved_to_a_name=len(
            {line.vendor for line in lines if line.vendor and line.vendor_name}
        ),
        **excluded,
    )
    logger.info(
        "I08 register: %d %s lines of %d candidates -- %d open, %d closed "
        "(%d overdue; left out: %d blocked, %d deleted in SAP, %d on an RFQ, "
        "%d received in full but not closed)",
        stats.total_lines,
        "repair" if line_type == REPAIR else "new-purchase",
        stats.candidates_scanned,
        stats.open_lines,
        stats.total_lines - stats.open_lines,
        stats.overdue_lines,
        stats.excluded_blocked_lines,
        stats.excluded_deleted_lines,
        stats.excluded_rfq_lines,
        stats.excluded_received_lines,
    )
    return lines, stats


def open_repair_index(
    lines: Sequence[RepairLine],
) -> dict[tuple[str, str | None], tuple[int, Decimal]]:
    """(material, plant) -> (open line count, quantity out for repair).

    The join point between W5.2 and W5.1: this is what gives every universe row
    its ``hasOpenRepair`` flag without the universe model needing to know
    anything about item categories or purchase orders. Every register line is
    open in SAP, so every one counts.
    """
    index: dict[tuple[str, str | None], tuple[int, Decimal]] = {}
    for line in lines:
        key = (line.material_id, line.plant)
        count, qty = index.get(key, (0, ZERO))
        index[key] = (count + 1, qty + line.qty_under_repair)
    return index

def with_requisition_details(
    lines: Sequence[RepairLine],
    requisitions: Mapping[tuple[str, str], Mapping],
    reservations: Mapping[tuple[str, str], tuple[str, date | None]] | None = None,
) -> list[RepairLine]:
    """Each line with its repair PR's date, department, user and reservation.

    Two different users land here and they must not be confused: the PR's
    ERNAM (who typed it) and the reservation's USNAM (who wanted the unit).

    ``requisitions`` maps (BANFN, BNFPO) to a PR row with ``badat`` and
    ``afnam`` -- the rows the requisition loader reads anyway (27-Oct-2026), so
    EBAN is not read twice. A line whose PR is not among them keeps None: the
    PR was not read, which is not the same as "no department".

    ``reservations`` maps the same key to a ``ReservationRef`` -- the repair
    order's number, date and user
    (:func:`app.initiatives.i8.requisitions.index_reservations`). It is a
    SEPARATE lookup rather than another column on the PR row because the two
    answer differently: the PR row comes from EBAN and is absent when the PR
    was not read, while the reservation comes from RESB and is absent when no
    repair order names the PR -- which is the normal case for a new-buy line,
    not a gap. Folding them together would make "no reservation" and "PR not
    read" the same empty cell.
    """
    reservations = reservations or {}
    out: list[RepairLine] = []
    for line in lines:
        key = (line.pr_number, line.pr_item) if line.pr_number and line.pr_item else None
        pr = requisitions.get(key) if key is not None else None
        reservation = reservations.get(key) if key is not None else None
        if pr is None and reservation is None:
            out.append(line)
            continue
        out.append(
            replace(
                line,
                pr_requested_on=pr["badat"] if pr is not None else line.pr_requested_on,
                pr_department=pr["afnam"] if pr is not None else line.pr_department,
                pr_created_by=pr["ernam"] if pr is not None else line.pr_created_by,
                pr_doc_type=pr["bsart"] if pr is not None else line.pr_doc_type,
                reservation=reservation.number if reservation else None,
                reservation_item=reservation.item if reservation else None,
                reservation_created_on=reservation.created_on if reservation else None,
                reservation_created_by=reservation.created_by if reservation else None,
                reservation_goods_recipient=reservation.goods_recipient if reservation else None,
            )
        )
    return out


def with_raised_dates(
    lines: Iterable[RepairLine], cfg: I8Settings, *, today: date
) -> list[RepairLine]:
    """Date every line by its requisition, and un-date the ones with none.

    **Why this exists.** A PO line used to be dated ``row["erdat"] or po_date``.
    SAP does not send EKPO.ERDAT -- it is not among raw_ekpo's 20 columns, so
    the view serves it null on all 543,308 rows -- which made the fallback the
    rule: every PO line was dated by its PO HEADER (EKKO.AEDAT). On a framework
    order that header is the contract, not the order. PO 4600001566 carries
    4,348 lines under a 2022-10-31 header and PO 4600000235's are all dated
    2016-07-09, so lines were being aged from the day somebody set up a
    contract (measured 11-Dec-2026).

    **The rule, ruled by the user 11-Dec-2026:** a line is dated by the
    requisition it was raised from (EBAN.BADAT), and a line with no requisition
    is not dated at all. Not dated means no raised date, no days open, no aging
    band and no lead-time verdict -- rather than a number computed off the
    wrong event. ``_raised_in`` already drops an undated row from a date
    window, so the register's date filter follows without changing.

    That is not the loss it sounds like. Of the 2,787 rows on the 2-Dec-2026
    copy, the 988 with a requisition are the ones with anything on order --
    982 of them carry an outstanding quantity. The 1,799 without one carry
    ZERO outstanding on 1,798, no promised date on 1,798, and were supplying
    1,718 of the register's 1,858 "beyond lead time" verdicts purely because a
    2016 contract header made them look ten years old.

    Runs after :func:`with_requisition_details`, which is what puts
    ``pr_requested_on`` on the line; before it every line still carries the
    header date and this would un-date all of them.
    """
    out: list[RepairLine] = []
    for line in lines:
        raised_at = line.pr_requested_on
        if raised_at == line.raised_at:
            out.append(line)
            continue

        # Every figure below is derived from the raised date, so they move
        # together or they disagree -- which is the bug this fixes.
        elapsed = elapsed_days(raised_at=raised_at, today=today)
        stage_started = max(
            (d for d in (raised_at, line.dispatched_at) if d is not None),
            default=None,
        )
        out.append(
            replace(
                line,
                raised_at=raised_at,
                days_open=elapsed,
                days_elapsed=elapsed,
                days_in_current_stage=days_between(stage_started, today),
                aging_bucket=aging_bucket(elapsed, cfg.aging_band_boundaries_list),
            )
        )
    return out
