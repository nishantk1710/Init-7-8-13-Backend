"""Open repair PRs: repairs SAP has been asked for that have no PO yet.

Why this exists
---------------
The register is built from repair PO lines, so a repair is invisible to I08
until purchasing turns its PR into a PO. On the 15-Oct-2026 extract (a copy of
SAP QA) that is 108 repairs nobody here could see -- 68 at 1300 and 40 at 1500
-- and it takes the 80-series parts with an open repair from 46 to 94. This
module finds them; the register (behind ``I8_REPAIR_REQUESTS_ENABLED``) and the
assistant serve them.

Where a repair PR comes from
----------------------------
A repair starts as a repair ORDER: a reservation whose line for the faulty unit
carries movement type 543 (``I8_REPAIR_RESERVATION_MOVEMENT_TYPE``). That line
names the repair PR raised from it (RESB.BANFN/BNFPO), and the PR is what
purchasing converts. So the PRs here are exactly the ones a repair order's 543
line names -- not every PR with an item category, and not every PR on an
80-series part: new-buy PRs are raised by MRP and the inventory controllers and
carry no reservation at all (3 of 6,259 on 26-Oct-2026).

The open rule, all three at once (ruled 26-Oct-2026)
----------------------------------------------------
1. The PR item is not deleted (EBAN.LOEKZ, ``I8_REQUISITION_DELETED_INDICATOR``
   -- 'X' on EBAN, NOT EKPO's 'L').
2. No live PO points back to it: no EKPO line naming this BANFN/BNFPO that is
   not deleted and is not on a request for quotation. A BLOCKED PO still counts
   as a PO -- the repair has been ordered, SAP is holding it -- and a PO with no
   EKKO header counts as live, as it does in the register. Since 4-Nov-2026 the
   PO line the PR names itself (EBAN.EBELN/EBELP) counts too, under the same
   test: PR 2000029202 named a blocked service line ("BER - MOTOR ELEC
   15KW...") that never named the PR back, and read as still waiting for a PO.
3. At least one of its 543 lines is neither deleted (RESB.XLOEK) nor
   final-issued (RESB.KZEAR): the repair order still wants the unit repaired.

On the 15-Oct extract that is 108. Each looser reading over-counts, and the
numbers say by how much: ignoring the PR deletion gives 156; "no live PO" alone
gives 122; treating a blocked PO as no PO gives 117.

Every value read off SAP is a setting, compared in a small named predicate --
the same discipline as ``register.py``, and ``tests/test_i8_rules.py`` holds this
module to it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.initiatives.i8.aging import aging_bucket, elapsed_days
from app.initiatives.i8.config import I8Settings, get_i8_settings
from app.initiatives.i8.material_number import is_eighty_series
from app.initiatives.i8.register import _HEADER_SQL, is_repair_requisition, timed_step
from app.initiatives.i8.staged import Sources, reading
from app.shared.sql_lists import fetch_in_chunks

logger = get_logger(__name__)

ZERO = Decimal(0)

# The repair status of a repair with no PO yet. The first member of the
# frontend's RepairStatus union; the register's PO rows are PO_ISSUED or
# AT_VENDOR (register.py).
PR_RAISED = "PR Raised"

# The overdue status of a repair with no PO yet. Nothing has been ordered, so
# there is no promised date to be late against -- not NO_DUE_DATE, which says
# a PO exists without one. PO rows never carry it (aging.OVERDUE_STATES).
NOT_ORDERED = "NOT_ORDERED"


@dataclass(frozen=True)
class RepairRequest:
    """One open repair PR item with no PO yet. Built only when all three parts
    of the open rule hold -- see the module docstring."""

    purchase_requisition: str
    """EBAN.BANFN."""
    item: str
    """EBAN.BNFPO, leading zeros stripped as every key is ('10', not '00010')."""
    material_id: str
    plant: str | None
    description: str | None
    """EBAN.TXZ01, the PR's own short text."""
    quantity: Decimal
    """EBAN.MENGE. Zero when SAP sent none, never guessed."""
    unit: str | None
    requested_on: date | None
    """EBAN.BADAT, the PR date. What days open and the aging band count from."""
    need_date: date | None
    """EBAN.LFDAT, the delivery date the PR asks for."""
    department: str | None
    """EBAN.AFNAM: the 5-digit department code (all 2,418 undeleted repair PRs
    carry one, 26-Oct-2026). A code; the name is looked up where it is served."""
    requisition_status: str | None
    """EBAN.STATU, as SAP sent it."""
    document_type: str | None
    """EBAN.BSART, as SAP sent it. Not a gate."""
    repair_order: str | None
    """RESB.AUFNR on the repair order's open 543 line, when it names one."""
    reservation: str | None
    """RESB.RSNUM of that line: the repair order's reservation."""
    days_open: int | None
    """BADAT to the reference date. None when the PR has no date."""
    aging_bucket: str | None
    """Banded on ``days_open`` with the register's own bands."""

    @property
    def key(self) -> tuple[str, str]:
        return (self.purchase_requisition, self.item)

    @property
    def row_id(self) -> str:
        """The register row id: ``PR-{BANFN}-{BNFPO}``. A PO row's id is
        ``{EBELN}-{EBELP}``; the prefix keeps the two apart, and the frontend
        splits at the LAST hyphen, giving document ``PR-{BANFN}``."""
        return f"PR-{self.purchase_requisition}-{self.item}"

    created_by: str | None = None
    """EBAN.ERNAM: the SAP user who keyed the PR in. Not the requester -- the
    person who wanted the unit raised the reservation, and that is
    :attr:`reservation_created_by` (RESB.USNAM), which SAP has sent since its
    December 2026 transport."""

    reservation_created_on: date | None = None
    """RESB.CRDAT of the reservation that raised this PR: when it was
    created. RKPF is not in the feed, so this is the answer to the reservation
    date rather than RKPF-RSDAT (ruled 2-Dec-2026)."""

    reservation_created_by: str | None = None
    """RESB.USNAM of that reservation: the SAP user who created it -- the
    register's Created by. A SAP user ID; the name is looked up where it is
    served (:mod:`app.shared.sap_user_names`)."""

    reservation_goods_recipient: str | None = None
    """RESB.WEMPF of that reservation, as typed: the register's Requester
    (7-Dec-2026). Free text -- a name, a user ID, a role or a place."""

    reservation_item: str | None = None
    """RESB.RSPOS of the line that names this PR: the register shows the
    reservation as RSNUM/RSPOS (8-Dec-2026). None when only the PR's own
    RSNUM is known."""


@dataclass(frozen=True)
class RequestStats:
    """How the open repair PRs were arrived at, so the count reconciles.

    Each excluded PR is counted once, under the first part of the rule it
    fails, in this order: deleted PR, live PO, reservation line(s) closed.
    """

    open_repair_requests: int = 0
    requisitions_excluded_deleted: int = 0
    requisitions_excluded_live_po: int = 0
    requisitions_excluded_reservation_closed: int = 0
    repair_reservation_lines: int = 0
    """The 543 lines naming a PR, on an 80-series part, that were read."""
    requisitions_not_found: int = 0
    """PRs a 543 line names that the in-scope 80-series PR lines do not hold.
    Reported rather than absorbed: such a repair cannot be shown at all."""


# --- the rule, one predicate per part ----------------------------------------


def is_repair_reservation_line(resb_row: Mapping, cfg: I8Settings) -> bool:
    """Whether this reservation line is a repair order's line for the faulty
    unit (RESB.BWART) and names the PR raised from it (RESB.BANFN)."""
    return resb_row["bwart"] == cfg.repair_reservation_movement_type and bool(resb_row["banfn"])


def is_reservation_line_closed(resb_row: Mapping, cfg: I8Settings) -> bool:
    """Whether the repair order no longer wants this unit: the line is deleted
    (RESB.XLOEK) or final-issued (RESB.KZEAR)."""
    return (
        resb_row["xloek"] == cfg.reservation_deleted_indicator
        or resb_row["kzear"] == cfg.reservation_final_issue_indicator
    )


@dataclass(frozen=True)
class ReservationRef:
    """The repair order a PR came from: its number, when it was created, and
    who created it.

    A record rather than a tuple since 7-Dec-2026, when RESB.USNAM made it
    three fields: ``reservation[1]`` read as a date at one call site and as
    something else at the next is how the wrong column reaches a screen.
    """

    number: str
    """RESB.RSNUM."""
    created_on: object = None
    """RESB.CRDAT."""
    created_by: str | None = None
    """RESB.USNAM: the SAP user who raised it -- the register's Created by."""
    goods_recipient: str | None = None
    """RESB.WEMPF, the goods recipient, as typed: the register's Requester
    on a repair raised directly in SAP (7-Dec-2026)."""
    item: str | None = None
    """RESB.RSPOS: the reservation item that names the PR, shown as
    RSNUM/RSPOS (8-Dec-2026)."""


def _typed(value: object) -> str | None:
    """Free text as typed in SAP, or None when blank (RESB.WEMPF)."""
    return (str(value).strip() or None) if value is not None else None


def index_reservations(
    resb_rows: Iterable[Mapping], cfg: I8Settings
) -> dict[tuple[str, str], ReservationRef]:
    """``(BANFN, BNFPO) -> ReservationRef``: the repair order each PR came
    from, when it was created and by whom.

    The register shows this beside every line (23-Nov-2026). The rows are
    already read once per build for the open-PR and new-buy checks, so this is
    an index over them rather than a second pass at RESB.

    **A PR can be named by lines of more than one reservation.** Two repair
    orders raising one PR is unusual but real, and the register has one cell
    for it. The lowest number wins -- the earliest reservation, and stable
    across builds, which a set's iteration order would not be. The detail page
    is where several would belong if anyone asks for them.
    """
    reservations: dict[tuple[str, str], ReservationRef] = {}
    for row in resb_rows:
        if not is_repair_reservation_line(row, cfg):
            continue
        rsnum = (row["rsnum"] or "").strip()
        if not rsnum:
            continue
        rspos = (row.get("rspos") or "").strip() or None
        key = (row["banfn"], row["bnfpo"])
        current = reservations.get(key)
        # The date and the user travel with the number they belong to, so the
        # record can never describe two different reservations. The lowest
        # (RSNUM, RSPOS) wins: two items of one reservation naming one PR
        # resolve the same way two reservations do.
        if current is None or (rsnum, rspos or "") < (current.number, current.item or ""):
            reservations[key] = ReservationRef(
                number=rsnum,
                created_on=row.get("crdat"),
                created_by=row.get("usnam"),
                goods_recipient=_typed(row.get("wempf")),
                item=rspos,
            )
    return reservations


def is_requisition_deleted(eban_row: Mapping, cfg: I8Settings) -> bool:
    """Whether SAP has deleted this PR item (EBAN.LOEKZ). EBAN marks it 'X',
    not EKPO's 'L' -- hence its own setting."""
    return eban_row["loekz"] == cfg.requisition_deleted_indicator


def has_live_purchase_order(
    pr_key: tuple[str, str],
    back_pointers: Mapping[tuple[str, str], Sequence[Mapping]],
    headers: Mapping[str, Mapping],
    cfg: I8Settings,
    forward_pointers: Mapping[tuple[str, str], Sequence[Mapping]] | None = None,
) -> bool:
    """Whether a live PO line goes with this PR: one that names the PR
    (``back_pointers``), or the one the PR names (``forward_pointers``,
    EBAN.EBELN/EBELP, 4-Nov-2026).

    Live: not deleted (EKPO.LOEKZ) and not on a request for quotation
    (EKKO.BSART). Blocked (the other LOEKZ value) is still live -- the repair
    has been ordered and SAP is holding it; treating it as no PO would add 9
    PRs on the 15-Oct extract. A line with no header is live: nothing says it
    is an RFQ, the register's own reading. A PR naming a PO line SAP has since
    deleted is still waiting (PR 2000029024 on the 15-Oct extract).
    """
    named = forward_pointers.get(pr_key, ()) if forward_pointers else ()
    for po in (*back_pointers.get(pr_key, ()), *named):
        if po["loekz"] == cfg.po_deleted_indicator:
            continue
        header = headers.get(po["ebeln"])
        if header is not None and header["bsart"] == cfg.rfq_doc_type:
            continue
        return True
    return False


def index_back_pointers(po_rows: Iterable[Mapping]) -> dict[tuple[str, str], list[Mapping]]:
    """(BANFN, BNFPO) -> the PO lines that name it."""
    index: dict[tuple[str, str], list[Mapping]] = defaultdict(list)
    for row in po_rows:
        if row["banfn"] and row["bnfpo"]:
            index[(row["banfn"], row["bnfpo"])].append(row)
    return dict(index)


def _item(value: str | None) -> str:
    """An item number compared without its padding: '00070' and '70' agree."""
    return (value or "").strip().lstrip("0")


def index_forward_pointers(
    eban_rows: Iterable[Mapping], po_rows: Iterable[Mapping]
) -> dict[tuple[str, str], list[Mapping]]:
    """(BANFN, BNFPO) -> the PO line the PR names itself (EBAN.EBELN/EBELP),
    when ``po_rows`` holds it. A line it does not hold is not guessed at: the
    PR then reads as it did before 4-Nov-2026."""
    named: dict[tuple[str, str], tuple[str, str]] = {}
    for row in eban_rows:
        if row["banfn"] and row["bnfpo"] and row.get("ebeln") and _item(row.get("ebelp")):
            named[(row["banfn"], row["bnfpo"])] = (row["ebeln"], _item(row["ebelp"]))
    if not named:
        return {}
    wanted = set(named.values())
    lines: dict[tuple[str, str], list[Mapping]] = defaultdict(list)
    for po in po_rows:
        key = (po["ebeln"], _item(po["ebelp"]))
        if key in wanted:
            lines[key].append(po)
    return {pr: lines[line] for pr, line in named.items() if line in lines}


# --- the classification, pure -------------------------------------------------


def _sort_key(request: RepairRequest) -> tuple:
    # BADAT first, an undated PR last; then the PR number and item as numbers
    # where they are numbers, so item 20 sorts before item 100.
    def number(value: str) -> tuple[int, int | str]:
        return (0, int(value)) if value.isdigit() else (1, value)

    return (
        request.requested_on is None,
        request.requested_on or date.min,
        number(request.purchase_requisition),
        number(request.item),
    )


def classify_repair_requests(
    resb_rows: Iterable[Mapping],
    eban_rows: Iterable[Mapping],
    back_pointers: Mapping[tuple[str, str], Sequence[Mapping]],
    headers: Mapping[str, Mapping],
    cfg: I8Settings,
    reference_date: date,
    forward_pointers: Mapping[tuple[str, str], Sequence[Mapping]] | None = None,
    by_document_type: bool = False,
) -> tuple[tuple[RepairRequest, ...], RequestStats]:
    """The open repair PRs among ``resb_rows``, and how the rest fell out.

    No database: the loader and the extract check both call this. Rows are
    mappings with the ``v_resb`` / ``v_eban`` column names; ``back_pointers``
    comes from :func:`index_back_pointers` over EKPO lines (with ``ebeln``,
    ``loekz``), ``forward_pointers`` from :func:`index_forward_pointers`,
    ``headers`` maps EBELN to an EKKO row (with ``bsart``).

    80-series parts only, in Python as everywhere else: the staged copies are
    narrowed with a superset LIKE, so the exact test has to happen here for a
    staged build and a direct one to agree.

    ``by_document_type`` switches how a repair PR is RECOGNISED (1-Dec-2026,
    behind ``I8_UNIFIED_REGISTER_ENABLED``). Off, it is a PR that a repair
    order's 543 line names, which is how this module has always worked. On, it
    is a PR whose document type says so (``is_repair_requisition``) -- SAP's
    ruling of 30-Nov-2026, which also says RESB cannot identify a repairable.

    The reservation does not stop being read when it is on. It stops being the
    way a repair is identified and stays what it always was underneath: the
    evidence that the repair order still wants the unit. A PR that names no
    reservation at all is no longer excluded for it -- 3 of 6,343 repair PRs
    on the 24-Nov-2026 export name none, and under the old rule those three
    could not be seen at all.
    """
    reservation_lines: dict[tuple[str, str], list[Mapping]] = defaultdict(list)
    read = 0
    for row in resb_rows:
        if not is_repair_reservation_line(row, cfg) or not is_eighty_series(row["matnr"], cfg):
            continue
        read += 1
        reservation_lines[(row["banfn"], row["bnfpo"])].append(row)

    requisitions = {
        (row["banfn"], row["bnfpo"]): row
        for row in eban_rows
        if row["banfn"] and row["bnfpo"] and is_eighty_series(row["matnr"], cfg)
    }

    # Which PRs are even candidates: the ones a repair order names, or -- since
    # 1-Dec-2026, behind the switch -- the ones whose document type says they
    # are repairs. Under the second rule a candidate may have no reservation
    # lines at all, which is a state the loop below now has to allow.
    if by_document_type:
        candidates: dict[tuple[str, str], Sequence[Mapping]] = {
            key: reservation_lines.get(key, [])
            for key, pr in requisitions.items()
            if is_repair_requisition(pr, cfg)
        }
    else:
        candidates = dict(reservation_lines)

    counts = {"deleted": 0, "live_po": 0, "closed": 0, "not_found": 0}
    found: list[RepairRequest] = []
    for key, lines in candidates.items():
        pr = requisitions.get(key)
        if pr is None:
            counts["not_found"] += 1
            continue
        # The order the exclusions are counted in, one each.
        if is_requisition_deleted(pr, cfg):
            counts["deleted"] += 1
            continue
        if has_live_purchase_order(key, back_pointers, headers, cfg, forward_pointers):
            counts["live_po"] += 1
            continue
        open_lines = [line for line in lines if not is_reservation_line_closed(line, cfg)]
        # Only a PR whose reservation lines are ALL closed is excluded for it.
        # A PR with none at all is not: there is no repair order saying the
        # unit is no longer wanted, so there is nothing to exclude it on. In
        # the reservation-first path every candidate has at least one line, so
        # this reads exactly as it did before.
        if lines and not open_lines:
            counts["closed"] += 1
            continue
        found.append(_build_request(pr, open_lines, reference_date, cfg))

    requests = tuple(sorted(found, key=_sort_key))
    stats = RequestStats(
        open_repair_requests=len(requests),
        requisitions_excluded_deleted=counts["deleted"],
        requisitions_excluded_live_po=counts["live_po"],
        requisitions_excluded_reservation_closed=counts["closed"],
        repair_reservation_lines=read,
        requisitions_not_found=counts["not_found"],
    )
    return requests, stats


def _build_request(
    pr: Mapping, open_lines: Sequence[Mapping], reference_date: date, cfg: I8Settings
) -> RepairRequest:
    # Two open 543 lines for one PR would be one repair asked for twice; the
    # lowest reservation and item is taken so the choice is stable.
    #
    # There may be none at all once a repair is recognised by its document type
    # (1-Dec-2026): 3 of 6,343 repair PRs on the 24-Nov-2026 export name no
    # reservation. Then the repair order and its reservation are simply not
    # known, and the PR's own RSNUM -- empty on exactly those rows -- is what
    # the request carries, rather than this raising on an empty sequence.
    line = (
        min(open_lines, key=lambda r: (r["rsnum"] or "", r["rspos"] or ""))
        if open_lines
        else None
    )
    days = elapsed_days(raised_at=pr["badat"], today=reference_date)
    return RepairRequest(
        purchase_requisition=pr["banfn"],
        item=pr["bnfpo"],
        material_id=pr["matnr"],
        plant=pr["werks"],
        description=pr["txz01"],
        quantity=pr["menge"] if pr["menge"] is not None else ZERO,
        unit=pr["meins"],
        requested_on=pr["badat"],
        need_date=pr["lfdat"],
        department=pr["afnam"],
        created_by=pr["ernam"],
        requisition_status=pr["statu"],
        document_type=pr["bsart"],
        repair_order=line["aufnr"] if line else None,
        reservation=(line["rsnum"] if line else None) or pr["rsnum"],
        reservation_created_on=line["crdat"] if line else None,
        reservation_created_by=line["usnam"] if line else None,
        reservation_goods_recipient=_typed(line.get("wempf")) if line else None,
        reservation_item=((line.get("rspos") or "").strip() or None) if line else None,
        days_open=days,
        aging_bucket=aging_bucket(days, cfg.aging_band_boundaries_list),
    )


# --- the loader ----------------------------------------------------------------

_RESERVATION_SQL = """
-- The repair orders' lines for the faulty unit. The movement type is a bound
-- setting, not a literal; the deletion and final-issue flags are read here and
-- judged in Python (requisitions.is_reservation_line_closed). Lines that name
-- no PR yet are read too (27-Oct-2026): the new-purchase check needs every
-- repair order's reservation number to tell a repair PR from a new-buy one
-- (acquisitions.repair_order_references); is_repair_reservation_line still
-- takes only the lines that name a PR here. The line text (SGTXT) carries the
-- assistant's R-reference since 27-Oct-2026 (repair_references.py).
select rsnum, rspos, matnr, werks, bwart, banfn, bnfpo, aufnr, xloek, kzear, sgtxt, crdat,
       usnam, wempf
from v_resb
where bwart = :movement_type
"""

_REQUISITION_SQL = """
-- The PR items those lines name. Every item of each PR is read and the match on
-- (BANFN, BNFPO) is made in Python, as the register matches its PO lines.
select banfn, bnfpo, matnr, werks, txz01, menge, meins, badat, lfdat, loekz,
       statu, bsart, afnam, ernam, rsnum, ebeln, ebelp
from v_eban
where banfn in :requisitions
"""


def fetch_repair_order_lines(
    db: Session, cfg: I8Settings | None = None, *, sources: Sources | None = None
) -> list[Mapping]:
    """Every repair order's line for the faulty unit (``v_resb``), read once
    per build: the open repair PRs and the new-purchase check both use them."""
    cfg = cfg or get_i8_settings()
    with timed_step("repair-order reservation lines (RESB)"):
        return list(
            db.execute(
                text(reading(_RESERVATION_SQL, sources)),
                {"movement_type": cfg.repair_reservation_movement_type},
            ).mappings()
        )


def load_repair_requests(
    db: Session,
    cfg: I8Settings | None = None,
    *,
    reference_date: date,
    candidates: Sequence[Mapping],
    sources: Sources | None = None,
    reservation_lines: Sequence[Mapping] | None = None,
    also_read: Iterable[str] = (),
    requisitions_out: dict[tuple[str, str], Mapping] | None = None,
    by_document_type: bool = False,
) -> tuple[tuple[RepairRequest, ...], RequestStats]:
    """The open repair PRs, read in three batches and classified in Python.

    ``also_read`` names more PRs to read in the same EBAN batch -- the repair
    PO lines' own PRs (EKPO.BANFN), which are repair PRs too but may no longer
    have an open 543 line naming them. ``requisitions_out``, when given, is
    filled with every PR row read, keyed (BANFN, BNFPO), open or not: the
    register takes each PO line's PR date and department from it
    (27-Oct-2026), so EBAN is read once per build.

    ``candidates`` is the EKPO pull the snapshot build already holds (with
    ``banfn``, ``bnfpo``, ``loekz``): it carries every PO line that could point
    back to a repair PR -- staged, it keeps repair and 80-series lines, and a
    repair PR is on an 80-series part -- and, since 4-Nov-2026, the lines on
    the POs an 80-series PR names itself, so EKPO is not read a second time.
    The headers are read only for those POs, through the register's own header
    query.

    ``reservation_lines`` are the repair-order lines when the caller has read
    them already (:func:`fetch_repair_order_lines`); None reads them here.
    """
    cfg = cfg or get_i8_settings()

    resb_rows = (
        list(reservation_lines)
        if reservation_lines is not None
        else fetch_repair_order_lines(db, cfg, sources=sources)
    )
    named = sorted({row["banfn"] for row in resb_rows if row["banfn"]} | {b for b in also_read if b})
    with timed_step("repair PRs (EBAN)"):
        eban_rows = (
            fetch_in_chunks(db, reading(_REQUISITION_SQL, sources), "requisitions", named) if named else []
        )

    wanted = {(row["banfn"], row["bnfpo"]) for row in resb_rows if row["banfn"]}
    back_pointers = index_back_pointers(
        row for row in candidates if (row["banfn"], row["bnfpo"]) in wanted
    )
    forward_pointers = index_forward_pointers(
        (row for row in eban_rows if (row["banfn"], row["bnfpo"]) in wanted), candidates
    )
    documents = sorted(
        {po["ebeln"] for pointers in (back_pointers, forward_pointers) for rows in pointers.values() for po in rows}
    )
    with timed_step("repair PRs' PO headers (EKKO)"):
        headers = (
            {r["ebeln"]: r for r in fetch_in_chunks(db, reading(_HEADER_SQL, sources), "documents", documents)}
            if documents
            else {}
        )

    if requisitions_out is not None:
        requisitions_out.update(
            ((row["banfn"], row["bnfpo"]), row) for row in eban_rows if row["banfn"] and row["bnfpo"]
        )
    requests, stats = classify_repair_requests(
        resb_rows, eban_rows, back_pointers, headers, cfg, reference_date, forward_pointers,
        by_document_type=by_document_type,
    )
    logger.info(
        "I08 repair PRs: %d open with no PO yet (left out: %d deleted, %d with a live PO, "
        "%d whose repair-order line is closed; %d named but not found)",
        stats.open_repair_requests,
        stats.requisitions_excluded_deleted,
        stats.requisitions_excluded_live_po,
        stats.requisitions_excluded_reservation_closed,
        stats.requisitions_not_found,
    )
    return requests, stats


# --- New purchases nobody has ordered yet (9-Dec-2026) ----------------------

#: Every undeleted 80-series requisition line that is NOT a repair.
#:
#: Read by material rather than by the PRs some other document names, because
#: nothing names these. A repair PR is found through its reservation's 543
#: line; a new purchase has no reservation at all -- 3 of 6,259 carry one
#: (26-Oct-2026) -- so the only way in is the material number.
_NEW_PURCHASE_SQL = """
select banfn, bnfpo, matnr, werks, txz01, menge, meins, badat, lfdat, loekz,
       statu, bsart, afnam, ernam, rsnum, ebeln, ebelp
from v_eban
where matnr like '80%'
  and coalesce(bsart, '') <> :repair_doc_type
"""


#: Just the request-for-quotation document numbers. One scan, no parameters.
_RFQ_DOCUMENTS_SQL = """
select ebeln from v_ekko where bsart = :rfq_doc_type
"""


def load_new_purchase_requests(
    db: Session,
    cfg: I8Settings | None = None,
    *,
    reference_date: date,
    candidates: Sequence[Mapping],
    sources: Sources | None = None,
) -> tuple[tuple[RepairRequest, ...], int]:
    """New-purchase PRs nobody has turned into a PO yet.

    The register is built from PO lines, so a new purchase is invisible to I08
    until purchasing orders it. That is 673 lines on the 2-Dec-2026 export --
    672 NB and 1 ZMPR -- and five of them were raised since the verdict
    cutover, judged correctly, and shown to nobody.

    The open rule is the repair one (:func:`load_repair_requests`) less its
    third condition:

    1. the PR item is not deleted (``EBAN.LOEKZ``);
    2. no live PO points back to it, and the PO it names itself is not live
       either (:func:`has_live_purchase_order`).

    The repair rule's third test -- that the reservation still wants the unit
    repaired -- has nothing to test here. No reservation raised these.

    Returns the requests and how many were left out for having a live PO.
    """
    cfg = cfg or get_i8_settings()

    with timed_step("new-purchase PRs (EBAN)"):
        rows = [
            row
            for row in db.execute(
                text(reading(_NEW_PURCHASE_SQL, sources)),
                {"repair_doc_type": cfg.repair_pr_doc_type},
            ).mappings()
            if is_eighty_series(row["matnr"], cfg)
        ]

    live = [row for row in rows if not is_requisition_deleted(row, cfg)]
    keys = {(row["banfn"], row["bnfpo"]) for row in live}
    back_pointers = index_back_pointers(
        row for row in candidates if (row["banfn"], row["bnfpo"]) in keys
    )
    forward_pointers = index_forward_pointers(live, candidates)

    # The headers, the cheap way round.
    #
    # The repair loader reads a header per PO its PRs name, which is fine for
    # the 2,500 PRs a reservation names. Here it is every non-repair PR in the
    # series, thousands of purchase orders, chunked into IN-lists against a
    # view with no index behind it -- it ran for over ten minutes and was
    # stopped.
    #
    # Nothing is actually wanted from a header except whether it is a request
    # for quotation, so ask for exactly that in one scan. A document missing
    # from this map reads as "no header", and
    # :func:`has_live_purchase_order` already treats that as a live PO -- the
    # same answer a non-RFQ header gives it.
    with timed_step("RFQ documents (EKKO)"):
        rfqs = {
            row[0]
            for row in db.execute(
                text(reading(_RFQ_DOCUMENTS_SQL, sources)), {"rfq_doc_type": cfg.rfq_doc_type}
            )
        }
    headers: dict[str, Mapping] = {ebeln: {"bsart": cfg.rfq_doc_type} for ebeln in rfqs}

    requests: list[RepairRequest] = []
    ordered = 0
    for row in live:
        key = (row["banfn"], row["bnfpo"])
        if has_live_purchase_order(key, back_pointers, headers, cfg, forward_pointers):
            ordered += 1
            continue
        # No reservation lines to hand in: a new purchase has none, and
        # _build_request already copes with that (3 repair PRs do too).
        requests.append(_build_request(row, (), reference_date, cfg))

    requests.sort(key=_sort_key)
    logger.info(
        "I08 new-purchase PRs: %d with no PO yet (left out: %d deleted, %d already ordered)",
        len(requests), len(rows) - len(live), ordered,
    )
    return tuple(requests), ordered
