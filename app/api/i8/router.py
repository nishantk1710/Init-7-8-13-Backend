"""HTTP routes for Initiative 08, mounted at /api/i8.

Routes parse input, call a service and shape a response. Every rule lives in
``app/initiatives/i8``, which is what makes the rules testable without an HTTP
client and what keeps the repair-PO convention in one place.

Read-only
---------
Every route here is a GET. Until 3-Nov-2026 two wrote: ``POST
/api/i8/attestations`` (a declaration from an I08 screen) and ``POST
/api/i8/exceptions/{id}/events`` (the exception queue's history). Declarations
are made only in the assistant now (``app.assistant.turns``), and the exception
queue was removed. **Nothing here writes to SAP, ever** -- the platform reads SAP
and records its own findings beside it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import date
from decimal import Decimal
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.i8.mappers import (
    material_history,
    attestation_item,
    coding_candidate_item,
    coding_candidate_meta,
    declaration_facets,
    declaration_item,
    declaration_meta,
    department_name,
    line_department,
    material_descriptions,
    register_facets,
    register_meta,
    repair_chain,
    request_chain,
    request_timeline,
    stock_split,
    timeline,
    universe_item,
    universe_meta,
)
from app.api.i8.schemas import (
    ASSISTANT_AI,
    ASSISTANT_NON_AI,
    ASSISTANT_USES,
    FreshnessResponse,
    JobMovementItem,
    SessionJobRepair,
    SessionJobReservation,
    SessionJobResponse,
    AttestationResponse,
    CodingCandidateResponse,
    CodingUnscreenedResponse,
    DeclarationResponse,
    FeaturesResponse,
    MaterialReference,
    RepairChain,
    RegisterImportSummary,
    RegisterResponse,
    RegisterVerdictSummary,
    RegisterViewCounts,
    RepairableUnitResponse,
    RepairDetail,
    RepairEvidenceItem,
    RepairRequestEvidenceItem,
    SnapshotInfo,
    SourceTableLoad,
    UniverseDetail,
    UniverseResponse,
    VerdictFigures,
)
from app.core.config import get_settings
from app.core.db import get_db, get_sessionmaker
from app.initiatives.i8.aging import aging_bucket as band_of
from app.initiatives.i8.aging import bucket_labels
from app.initiatives.i8.attestation import find as find_attestations
from app.initiatives.i8.coding_candidates import (
    CandidateSource,
    meets_confidence_threshold,
)
from app.initiatives.i8.config import I8Settings, get_i8_settings
from app.initiatives.i8.material_number import is_eighty_series, normalise
from app.initiatives.i8 import register_import
from app.initiatives.i8.assistant_verdict import store as verdict_store
from app.initiatives.i8.register import (
    CLOSED,
    LINE_TYPES,
    NEW_PURCHASE,
    OPEN,
    REPAIR,
    RepairLine,
)
from app.initiatives.i8.repairable_unit import assess as assess_repairable_unit
from app.initiatives.i8.requisitions import NOT_ORDERED, PR_RAISED, RepairRequest
from app.initiatives.i8.service import (
    AttestationView,
    Snapshot,
    SnapshotBuilding,
    SnapshotFailed,
    cached_snapshot,
    freshness,
    get_attestation_view,
    get_coding_screen,
    get_snapshot,
    peek_unscreened_count,
)
from app.initiatives.i8.universe import UniverseRow
from app.initiatives.i13.session_link import session_references, session_requesters, session_signed_in_users
from app.shared import get_criticality_source, sap_user_names

router = APIRouter(prefix="/i8", tags=["i8 - refurbishable spares"])

T = TypeVar("T")

#: Seconds a client should wait before retrying while the snapshot builds.
SNAPSHOT_RETRY_AFTER_SECONDS = 10


def import_run_dependency(
    db: Session = Depends(get_db),
    source: str | None = Query(
        None,
        description=(
            "Serve an imported register instead of this environment's own -- "
            "`prod` where one is loaded. Ignored unless I8_REGISTER_IMPORT_ENABLED "
            "is on and a run by that name is ready, so a request that asks for an "
            "import nobody loaded gets live data rather than an error."
        ),
    ),
):
    """The import run this request should be served from, or ``None``.

    Declared as a dependency rather than resolved per route so the snapshot
    and its verdicts cannot disagree about which register they are serving:
    FastAPI resolves it once per request and hands both the same answer.
    """
    return register_import.ready_run(db, source)


ImportRunDep = Annotated[object | None, Depends(import_run_dependency)]


def snapshot_dependency(
    db: Session = Depends(get_db),
    import_run=Depends(import_run_dependency),
) -> Snapshot:
    """The assembled I08 read models, built once per process.

    503 with ``Retry-After`` while it is unavailable -- the I13 contract, which
    the frontend already renders as "still preparing".

    When the request asks for an import and one is ready, that snapshot is
    served instead. It is already built, so none of the 503 below applies:
    an imported register never waits on this environment's build.
    """
    if import_run is not None:
        imported = register_import.decoded(import_run)
        if imported is not None:
            return imported
    try:
        return get_snapshot(db, wait_seconds=get_settings().i8_snapshot_wait_seconds)
    except SnapshotBuilding as building:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "status": "building",
                "message": "I08 data is being prepared. Retry shortly.",
                "startedAt": building.started_at.isoformat() if building.started_at else None,
            },
            headers={"Retry-After": str(SNAPSHOT_RETRY_AFTER_SECONDS)},
        ) from None
    except SnapshotFailed as failed:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "failed", "message": f"I08 data could not be prepared: {failed}"},
            headers={"Retry-After": str(SNAPSHOT_RETRY_AFTER_SECONDS * 6)},
        ) from None


SnapshotDep = Annotated[Snapshot, Depends(snapshot_dependency)]
SettingsDep = Annotated[I8Settings, Depends(get_i8_settings)]


def attestation_view_dependency(
    db: Session = Depends(get_db), snapshot: Snapshot = Depends(snapshot_dependency)
) -> AttestationView:
    """Coverage and the declaration queue.

    Cached separately from the snapshot: the snapshot turns over when its
    source is reloaded, but a declaration must be visible the moment the
    person who recorded it reloads the register.
    """
    return get_attestation_view(db, snapshot)


AttestationViewDep = Annotated[AttestationView, Depends(attestation_view_dependency)]
DbDep = Annotated[Session, Depends(get_db)]


def optional_db_dependency() -> Iterator[Session | None]:
    """A session, or None when one cannot be opened.

    For a route that is asked on EVERY page and has to answer anyway. The
    menu's badge is the only one: it needs a database for one thing only --
    checking that its cached count has not been overtaken by another worker --
    and a database that is unconfigured, paused or still resuming should cost
    it that check, not the whole answer. ``get_db`` would fail the request.
    """
    try:
        session = get_sessionmaker()()
    except Exception:  # noqa: BLE001 -- "no database" is an answer here, not a failure
        yield None
        return
    try:
        yield session
    finally:
        session.close()


OptionalDbDep = Annotated[Session | None, Depends(optional_db_dependency)]


#: What the register can be sorted by. One entry today; the shape is here so
#: adding a second is a line rather than a design.
SORTABLE_FIELDS: frozenset[str] = frozenset({"daysOpen", "avoidedValue"})


def _sorted_rows(
    rows: tuple[RepairLine | RepairRequest, ...],
    *,
    descending: bool,
    value_of,
    group_of=None,
) -> tuple[RepairLine | RepairRequest, ...]:
    """The rows in the order asked for, PO rows and PR rows together.

    **A row with no value sorts last whichever way the arrow points.** Ascending
    it would otherwise lead, descending it would lead the other way, and either
    way a reader looking for the oldest line gets a screen of blanks. "Unknown"
    is not a small number and it is not a large one.

    The key ends with the row's own identity so the order is total: rows that
    share a day keep a fixed sequence, and a page boundary falls in the same
    place on every request. Without it two rows with equal days could swap
    between pages and one would be served twice while another vanished.

    **A closed line sorts after every open one** (7-Dec-2026): the register
    shows it as Received or Closed rather than a count of days, so it is not
    "open" for any number of days to sort by.
    """
    def key(row: RepairLine | RepairRequest):
        group = group_of(row) if group_of else False
        value = value_of(row)
        return (
            group,
            value is None,
            -value if (descending and value is not None) else value or 0,
            row.key,
        )

    return tuple(sorted(rows, key=key))


def _days_open_of(row: RepairLine | RepairRequest):
    """None on a closed line: the register shows it as Received or Closed
    rather than a count of days, so there is no number to sort it by."""
    if getattr(row, "line_status", None) == CLOSED:
        return None
    return getattr(row, "days_open", None)


def _row_avoided_value(row: RepairLine | RepairRequest, stored: dict):
    """What this row's decision would have avoided, from verdicts in hand.

    Read off the same stored rows the column is served from, so the order a
    reader sorts into matches the figures they then read. Rows with no verdict
    -- most of them -- have no value and sort last either way."""
    key = _row_requisition_key(row)
    return _avoided_value(stored.get(key)) if key else None


def _paginate(
    items: Sequence[T], page: int, page_size: int
) -> tuple[list[T], int]:
    """One page, and the unpaged total.

    Paging is not optional: the register holds 1,225 lines and 788 of them are
    open. Sending them all in one response is how a UI table becomes unusable.
    """
    start = (page - 1) * page_size
    return list(items[start : start + page_size]), len(items)


def _matches(needle: str, *fields: str | None) -> bool:
    """Whether any of ``fields`` contains ``needle``, ignoring case.

    ``needle`` arrives trimmed and lower-cased. This is a queue screen's search
    box moved to the server, so it searches every row rather than the page the
    browser holds.
    """
    return any(needle in field.lower() for field in fields if field)


def _person_fields(*user_ids: str | None) -> tuple[str | None, ...]:
    """Each SAP user ID, followed by the name the screens print for it.

    The register shows Requester, Reservation created by and PR raised by as
    names where SAP has one and as the raw ID where it does not, so the search
    has to look through both -- a reader types what is in front of them.
    """
    fields: list[str | None] = []
    for user_id in user_ids:
        fields.append(user_id)
        fields.append(sap_user_names.name_for(user_id))
    return tuple(fields)


def _raised_in(raised: date | None, start: date | None, end: date | None) -> bool:
    """Whether ``raised`` falls in the window, either end open.

    A row SAP gave no date cannot be placed in a window, so it is left OUT
    rather than kept. "Raised in November" must not be answered with lines
    nobody can date; the register says as much beside the filter.
    """
    if raised is None:
        return False
    if start is not None and raised < start:
        return False
    if end is not None and raised > end:
        return False
    return True


def _stock_lookup(snapshot: Snapshot) -> dict[tuple[str, str | None], UniverseRow]:
    """(material, plant) -> universe row.

    Built once per request and passed down. Building it inside the per-line
    mapper instead would rebuild a 3,802-entry dict for every row on the page.
    """
    return {(row.material_id, row.plant): row for row in snapshot.universe}


def _chain(
    line: RepairLine,
    cfg: I8Settings,
    lookup: dict[tuple[str, str | None], UniverseRow],
    view: AttestationView | None = None,
) -> RepairChain:
    """A register row enriched with its material's stock position.

    Stock and reorder point live on the material+plant, not on the PO line, so
    they come from the universe rather than from a second query. The declaration
    comes from W5.3's attestation view for the same reason -- and because that
    table changes while the process runs, which the snapshot does not.
    """
    row = lookup.get((line.material_id, line.plant))
    return repair_chain(
        line,
        cfg,
        stock_on_hand=row.stock_on_hand if row else None,
        reorder_point=row.reorder_point if row else None,
        new_unit_lead_time_days=row.planned_delivery_days if row else None,
        criticality=row.criticality if row else None,
        declaration=view.declaration_by_line.get(line.key) if view else None,
        **stock_split(row, cfg),
    )


def _request_chain(
    request: RepairRequest,
    cfg: I8Settings,
    lookup: dict[tuple[str, str | None], UniverseRow],
    view: AttestationView | None = None,
) -> RepairChain:
    """A repair PR's register row, with its material's stock position from the
    universe -- the same lookups a PO row gets in :func:`_chain` -- and its
    declaration from the attestation view."""
    row = lookup.get((request.material_id, request.plant))
    return request_chain(
        request,
        cfg,
        stock_on_hand=row.stock_on_hand if row else None,
        reorder_point=row.reorder_point if row else None,
        new_unit_lead_time_days=row.planned_delivery_days if row else None,
        criticality=row.criticality if row else None,
        declaration=_request_declaration(request, view) if view else None,
        **stock_split(row, cfg),
    )


def _with_session_references(db: Session, chains: list[RepairChain]) -> list[RepairChain]:
    """The rows, each with how its declaration's session is quoted on screen,
    and -- for a line raised through the assistant -- that session's typed
    Requester and who was signed in (the register's Requester and Created by,
    7-Dec-2026).

    A request line's session ID is internal: the requester only ever saw
    ``R.../n``. One query each for the page; the ID stands in for a session
    that is no longer on record.
    """
    ids = {c.declaration_session_id for c in chains if c.declaration_session_id}
    refs = session_references(db, ids)
    typed = session_requesters(db, ids)
    signed_in = session_signed_in_users(db, ids)

    def update(sid: str) -> dict:
        name, email = signed_in.get(sid, (None, None))
        return {
            "declaration_session_reference": refs.get(sid, sid),
            "requested_for": typed.get(sid),
            "created_by_user": name,
            "created_by_user_email": email or None,
        }

    return [
        c.model_copy(update=update(c.declaration_session_id)) if c.declaration_session_id else c
        for c in chains
    ]


#: What the Verdict column reads where there is no verdict to show. Decided
#: here rather than on the screen, so the three sources of "nothing to say" --
#: a line type no reservation can raise, a line older than the cutover, and a
#: repair still waiting for a price -- all arrive as a word the column prints.
VERDICT_NOT_APPLICABLE = "NA"

#: A repair that has been captured but whose purchase order has not yet brought
#: a price. NOT ``NA``: that word says "never", and this line WILL carry a
#: verdict -- the figures for it are already written down, only the price is
#: missing. Ruled 9-Dec-2026, against showing NA for both.
VERDICT_AWAITING_PRICE = "Awaiting price"

#: The judged outcomes, in the words the TL chose (8-Dec-2026). "We disagree"
#: was his wording and was taken over a softer one on his ruling.
#: Judged, but there was not enough in SAP to reach a view. Served BLANK since
#: 9-Dec-2026 (TL's call) rather than as "Not enough to tell".
#:
#: It is 502 of 2,088 new purchases on the production copy -- 492 where the
#: movement history does not reach back to the line's day, 10 where no
#: purchase order of the part could be dated. It never lands on a repair, so
#: nothing with a saving on it is affected.
#:
#: Blank and NOT "No concern", which was the other way of hiding it: that
#: would have the screen say "we checked, nothing is wrong" on 502 lines where
#: the shelf could not be seen at all. Blank claims nothing. The hover still
#: says what happened, so a reader who asks gets a straight answer.
VERDICT_NOTHING_TO_SAY = ""

VERDICT_WORDS = {
    "QUESTIONED": "We disagree",
    "NO_CONCERN": "No concern",
    "CANNOT_TELL": VERDICT_NOTHING_TO_SAY,
    "VIA_ASSISTANT": VERDICT_NOT_APPLICABLE,  # unreachable: a session shows its ID
}

#: What the ``verdict`` filter offers, in the order the dropdown lists them:
#: every word the column can print, worst news first.
#:
#: A line the assistant raised is deliberately NOT here. Its column shows a
#: session ID, not a word, and there is no sensible dropdown entry for "one of
#: 2,400 different IDs" -- ``assistantUse=AI`` is the filter that finds those,
#: and it already existed when this one was asked for (9-Dec-2026).
VERDICT_FILTER_WORDS = (
    VERDICT_WORDS["QUESTIONED"],
    VERDICT_WORDS["NO_CONCERN"],
    VERDICT_AWAITING_PRICE,
    VERDICT_NOT_APPLICABLE,
)


def _with_verdicts(
    db: Session, chains: list[RepairChain], cfg: I8Settings, *, import_run=None
) -> list[RepairChain]:
    """The rows, each with what we make of the decision behind it.

    One query for the page, by key -- the register never scans the verdict
    table and never recomputes a verdict to serve it. A line with no stored
    row is not an error: it was raised before the cutover, or this hour's
    capture has not reached it yet. Either way it reads ``Non-AI``, which is
    true of it, and a new purchase reads ``NA`` because no reservation raises
    one and no session could ever name it.
    """
    if not cfg.assistant_verdict_enabled:
        return chains

    keys = [k for k in (_requisition_key(c) for c in chains) if k]
    if not keys:
        stored = {}
    elif import_run is not None:
        # The imported register's own verdicts. This environment's
        # i8_assistant_verdict is not read for an imported row and never
        # written to -- it belongs to this environment.
        stored = register_import.verdicts_for(db, import_run, keys)
    else:
        stored = verdict_store.read(db, keys)

    out: list[RepairChain] = []
    for chain in chains:
        key = _requisition_key(chain)
        row = stored.get(key) if key else None
        out.append(chain.model_copy(update=_verdict_update(chain, _served(row, cfg))))
    return out


def _register_universe(snapshot, cfg: I8Settings):
    """Every row the register can show, before a single filter is applied.

    Shared by the register and its summary cards (15-Dec-2026) so the two can
    never disagree about what "the whole register" is -- the cards are counted
    over this, and the register's filters narrow it.

    The repair PO lines, and -- while I8_UNIFIED_REGISTER_ENABLED is on -- the
    new-purchase ones beside them. This is the ONLY place the two halves meet.
    They are built and stored apart (``Snapshot.purchase_lines``) because
    ``lines`` feeds ``open_repair_index`` and through it the reservation
    assistant's "is a repair already open for this part"; joining them any
    earlier would let a new purchase answer that question.

    The requests are the requisitions nobody has ordered: the open repair PRs
    with no PO yet (27-Oct-2026), and since 9-Dec-2026 the new-purchase half
    of the same idea -- a new purchase was invisible until purchasing ordered
    it, which is 673 lines on the 2-Dec-2026 export and weeks of delay on
    each. Both sit behind ``I8_REPAIR_REQUESTS_ENABLED``, so with it off these
    tuples are empty and the register is exactly what it was.
    """
    lines = snapshot.lines
    if cfg.unified_register_enabled and snapshot.purchase_lines:
        lines = tuple(lines) + tuple(snapshot.purchase_lines)
    if not cfg.repair_requests_enabled:
        return lines, ()
    # getattr: a snapshot stored before this field existed, and every test
    # double, simply has no new purchases waiting.
    requests = tuple(snapshot.repair_requests) + tuple(
        getattr(snapshot, "new_purchase_requests", ())
    )
    return lines, requests


def _served(row, cfg: I8Settings):
    """The stored row, or None where this environment does not serve it.

    A row raised before THIS environment's cutover is dropped (9-Dec-2026):
    rows written before the cutover moved hold figures that were rewound
    rather than read, and the register must not show a calculated figure as a
    reading. The row keeps its place in the table -- it is still a record of
    that day -- and the line simply reads NA.

    Used by BOTH the column and the ``verdict`` filter, for the same reason
    :func:`_verdict_word` is: a filter that decided this for itself would
    stop agreeing with the column it filters.
    """
    if row is None or row.raised_on is None:
        return row
    return None if row.raised_on < cfg.assistant_verdict_cutover else row


def _requisition_key(chain: RepairChain) -> tuple[str, str] | None:
    """A row's PR, which is what a verdict is keyed by.

    ``repair_pr`` is a document reference, not a string: the number and the
    item travel together. A row whose PR has no item cannot be matched to a
    stored verdict and reads as unjudged rather than matching the wrong one.
    """
    ref = chain.repair_pr
    if ref is None or not ref.document_number or not ref.line:
        return None
    return (ref.document_number.strip(), ref.line.strip())


def _row_requisition_key(row: RepairLine | RepairRequest) -> tuple[str, str] | None:
    """:func:`_requisition_key` for a row the register has not made a chain of
    yet -- which is every row, while the filters are still narrowing.

    It has to read the two kinds separately because they name the requisition
    differently: a PO row carries the PR it came from, a PR row IS the PR.
    These are the same two fields :func:`mappers` builds ``repair_pr`` from,
    so the key a row is filtered by is the key its chain is later read by.
    """
    if isinstance(row, RepairRequest):
        number, item = row.purchase_requisition, row.item
    else:
        number, item = row.pr_number, row.pr_item
    if not number or not item:
        return None
    return (number.strip(), item.strip())


def _verdict_word(row) -> str:
    """What the Session / Verdict column prints for a stored row, or for the
    absence of one.

    The ONE place the word is decided, because two callers need it and must
    never disagree: the page, which hangs it on the chain it serves, and the
    ``verdict`` filter, which has to know it for every matching row before the
    page is cut. A filter that worked the word out a second way would quietly
    stop agreeing with the column it filters the day either side changed.
    """
    if row is None:
        # Never captured: raised before the cutover, or this hour's capture has
        # not reached it. Either way there is no verdict and never will be for
        # the first case, which is what NA says. Whether the assistant saw it
        # is the tag column's business now, not this one's.
        return VERDICT_NOT_APPLICABLE
    if row.session_id:
        # The assistant raised it: the column shows the session, not a word.
        return row.session_id
    if row.status != "JUDGED":
        # Captured, waiting for its purchase order to bring a price. Only a
        # repair ever gets here -- no new-purchase rule needs a price.
        return VERDICT_AWAITING_PRICE
    return VERDICT_WORDS.get(row.outcome or "", VERDICT_NOT_APPLICABLE)


def _row_verdict_word(row: RepairLine | RepairRequest, stored: dict) -> str:
    """The word a row's Verdict column will print, read off verdicts already
    in hand. No query: the caller reads the table once for the whole filter."""
    key = _row_requisition_key(row)
    return _verdict_word(stored.get(key) if key else None)


#: The two rules that name a cost, and how each turns into one. Ruled by the
#: TL on 9-Dec-2026, which is also why the other three rules went: a finding
#: nobody can put a figure on is an argument, not a finding.
STOCK_COVERED = "STOCK_COVERED"
DEARER_THAN_NEW = "DEARER_THAN_NEW"


def _avoided_value(row) -> Decimal | None:
    """What a questioned decision would have avoided spending.

    Avoided cost, NOT money recovered: the purchase happened and nobody got
    anything back. The column is worded to match.

    Worked out from the figures stored on the day rather than kept in a column
    of its own, so it cannot drift from them -- every input is frozen, so the
    answer is too, and no migration was needed to add it.

    One value per line, never one per rule. Only one of the two can apply to a
    given line anyway -- the first is a new-purchase rule and the second a
    repair rule -- but the point stands if a third is ever added: two rules
    firing on one line does not mean two purchases were avoidable.
    """
    if row is None or row.status != "JUDGED" or row.outcome != "QUESTIONED":
        return None
    quantity = row.quantity
    if quantity is None or quantity <= 0:
        return None
    codes = set(row.rule_codes)

    if STOCK_COVERED in codes:
        # The whole purchase: it need not have been raised at all. The order's
        # own price where it has one -- a new purchase is judged before its PO
        # exists, so often it does not -- else what SAP says one costs.
        price = row.line_value if row.line_value is not None else row.new_price
        return quantity * price if price and price > 0 else None

    if DEARER_THAN_NEW in codes:
        # The EXCESS only. Repairing was not itself avoidable; paying more than
        # a replacement was. The rule cannot fire without both figures.
        if row.line_value is None or row.new_price is None:
            return None
        return quantity * (row.line_value - row.new_price)

    return None


def _verdict_figures(row) -> VerdictFigures:
    """The day's figures, as they were written down. Served on every stored
    row, judged or not: a line still waiting for its price has a shelf and an
    order book behind it, and those are what a reader wants to see while the
    verdict is still pending."""
    return VerdictFigures(
        day=row.raised_on,
        day_basis=row.raised_on_basis,
        stock_on_day=row.stock_on_day,
        stock_is_floor=row.stock_is_floor,
        stock_condition_unknown=row.stock_condition_unknown,
        reorder_point=row.reorder_point,
        open_po_on_day=row.open_po_on_day,
        open_po_lines=row.open_po_lines,
        open_po_all=row.open_po_all,
        po_dating_known=row.po_dating_known,
        line_value=row.line_value,
        new_price=row.new_price,
    )


def _verdict_update(chain: RepairChain, row) -> dict:
    word = _verdict_word(row)

    if row is None:
        return {"verdict": word}

    figures = _verdict_figures(row)
    avoided = _avoided_value(row)

    if row.session_id:
        return {"verdict": word, "verdict_captured": row.capture_kind, "verdict_figures": figures}

    if row.status != "JUDGED":
        return {"verdict": word, "verdict_captured": row.capture_kind, "verdict_figures": figures}

    findings = row.findings or ()
    return {
        "verdict": word,
        "verdict_figures": figures,
        "verdict_avoided_value": avoided,
        "verdict_headline": findings[0]["headline"] if findings else row.reason,
        "verdict_rules": tuple(row.rule_codes),
        "verdict_findings": tuple(findings),
        "verdict_captured": row.capture_kind,
        "verdict_price_checked": row.price_checked,
    }


def _criticality_of(
    line: RepairLine | RepairRequest, lookup: dict[tuple[str, str | None], UniverseRow]
) -> str | None:
    """The rating a register row shows: its material's, at its plant."""
    row = lookup.get((line.material_id, line.plant))
    return row.criticality if row else None


#: How a PR row's document is named on the detail route and in a declaration:
#: ``PR-{BANFN}``, the register row id ``PR-{BANFN}-{BNFPO}`` split at its last
#: hyphen.
_REQUEST_PREFIX = "PR-"


def _item_key(item: str) -> str:
    """A PR item as the snapshot keys it: leading zeros stripped ('10')."""
    return item.strip().lstrip("0") or item.strip()


def _reference_typed(snapshot: Snapshot, banfn: str | None, bnfpo: str | None) -> str | None:
    """The R-reference typed on the repair order of this PR, as read
    (repair_references.py) -- for the timeline's "how it is linked" line."""
    if not banfn or not bnfpo:
        return None
    for ref_banfn, ref_bnfpo, _, ref_text in getattr(snapshot, "repair_references", ()):
        if ref_banfn == banfn and _item_key(ref_bnfpo) == _item_key(bnfpo):
            return ref_text
    return None


def _declaration_status_of(line: RepairLine, view: AttestationView) -> str:
    """What a register row's Declaration Status cell says: the queue row's
    status, or "Required" for a line the queue has no row for -- the default
    ``repair_chain`` applies."""
    row = view.declaration_by_line.get(line.key)
    return row.status if row is not None else "Required"


def _assistant_use_of(line: RepairLine, view: AttestationView | None) -> str:
    """Whether the reservation assistant raised this line.

    Read off the declaration the attestation view already holds, for the same
    reason :func:`_declaration_status_of` is: it is available BEFORE the page
    is cut, so the filter can narrow on it. The session reference resolved in
    :func:`_with_session_references` is the same fact arriving too late to
    filter by.

    Non-AI on every line today -- nobody has raised a repair through the
    assistant, and no reservation raises a new purchase at all.
    """
    if view is None:
        return ASSISTANT_NON_AI
    row = view.declaration_by_line.get(line.key)
    return ASSISTANT_AI if row is not None and row.declaration_session_id else ASSISTANT_NON_AI


def _request_declaration(request: RepairRequest, view: AttestationView):
    """A repair PR's declaration-queue row. Its ``related_repair_id`` is the
    PR's row id ``PR-{BANFN}-{BNFPO}``, so the view's index holds it under
    (``PR-{BANFN}``, BNFPO) -- apart from every PO line's key."""
    return view.declaration_by_line.get(tuple(request.row_id.rsplit("-", 1)))


def _request_declaration_status(request: RepairRequest, view: AttestationView) -> str:
    """The same for a repair PR row (27-Oct-2026: PRs can be declared on)."""
    row = _request_declaration(request, view)
    return row.status if row is not None else "Required"


def _request_assistant_use(request: RepairRequest, view: AttestationView | None) -> str:
    """The same for a repair PR row."""
    if view is None:
        return ASSISTANT_NON_AI
    row = _request_declaration(request, view)
    return ASSISTANT_AI if row is not None and row.declaration_session_id else ASSISTANT_NON_AI


# --- W5.1: the repairable universe ----------------------------------------


@router.get(
    "/universe",
    response_model=UniverseResponse,
    summary="Repairable materials (80-series), one row per material + plant",
)
def get_universe(
    snapshot: SnapshotDep,
    cfg: SettingsDep,
    plant: str | None = Query(None, description="Plant code, e.g. 1300"),
    criticality: str | None = Query(
        None, description="NORMAL, OBSOLETE, CRITICAL, IMPACT or INSURANCE"
    ),
    has_open_repair: bool | None = Query(
        None, alias="hasOpenRepair", description="Only materials out for repair"
    ),
    in_material_master: bool | None = Query(
        None,
        alias="inMaterialMaster",
        description=(
            "Only materials the MARA extract knows. Set true to reproduce the "
            "362-material figure quoted in the plan; the full universe is "
            "roughly ten times that."
        ),
    ),
    search: str | None = Query(None, description="Material number or description"),
    page: int = Query(1, ge=1),
    page_size: int = Query(None, alias="pageSize", ge=1),
) -> UniverseResponse:
    page_size = min(page_size or cfg.default_page_size, cfg.max_page_size)

    rows = snapshot.universe
    if plant:
        rows = tuple(r for r in rows if r.plant == plant)
    if criticality:
        wanted = criticality.strip().upper()
        rows = tuple(r for r in rows if r.criticality == wanted)
    if has_open_repair is not None:
        rows = tuple(r for r in rows if r.has_open_repair is has_open_repair)
    if in_material_master is not None:
        rows = tuple(r for r in rows if r.in_material_master is in_material_master)
    if search:
        needle = search.strip().lower()
        rows = tuple(
            r
            for r in rows
            if needle in r.material_id.lower()
            or (r.description and needle in r.description.lower())
        )

    page_rows, total = _paginate(rows, page, page_size)
    return UniverseResponse(
        items=[universe_item(row, cfg) for row in page_rows],
        page=page,
        page_size=page_size,
        total=total,
        meta=universe_meta(snapshot.universe_stats),
        reference_date=snapshot.reference_date,
    )


@router.get(
    "/universe/{material_id}",
    response_model=UniverseDetail,
    summary="One repairable material, its plants and its repair history",
)
def get_universe_material(
    material_id: str,
    snapshot: SnapshotDep,
    cfg: SettingsDep,
    view: AttestationViewDep,
) -> UniverseDetail:
    # Normalised on the way in, so a caller may pass either the extract form
    # (8000005632) or the zero-padded CPI form (000000008000005632).
    key = normalise(material_id)
    if key is None or not is_eighty_series(key, cfg):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"{material_id!r} is not a repairable 80-series material number."
            ),
        )

    rows = snapshot.material(key)
    lines = snapshot.lines_for_material(key)
    if not rows and not lines:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No repairable material {key} in this extract.",
        )

    description = next(
        (r.description for r in rows if r.description),
        next((line.description for line in lines if line.description), None),
    )
    return UniverseDetail(
        material=MaterialReference(
            material_id=key, material_code=key, description=description
        ),
        plants=[universe_item(row, cfg) for row in rows],
        repair_lines=[
            _chain(line, cfg, _stock_lookup(snapshot), view)
            for line in lines
        ],
    )


# --- W5.2: the repair register --------------------------------------------


@router.get(
    "/register-import/summary",
    response_model=RegisterImportSummary,
    summary="The imported register available here, if any",
)
def get_register_import_summary(
    db: DbDep,
    source: str = Query("prod", description="The name an import was loaded under"),
) -> RegisterImportSummary:
    """What the page asks before it decides which register to request.

    404 when there is nothing loaded, the flag is off, or the stored run is
    of a shape this code cannot read. The page treats all three the same way
    -- it asks for the live register -- so they do not need telling apart,
    and saying which would only describe this environment's configuration to
    anyone who asked.
    """
    found = register_import.summary(db, source)
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No imported register is being served here.",
        )
    return RegisterImportSummary(
        source=found.source,
        exported_at=found.exported_at,
        reference_date=found.reference_date,
        lines=found.lines,
        verdicts=found.verdicts,
    )


@router.get(
    "/register",
    response_model=RegisterResponse,
    summary="Open repair lines, at material + repair-PO-line grain",
)
def get_register(
    db: DbDep,
    snapshot: SnapshotDep,
    cfg: SettingsDep,
    view: AttestationViewDep,
    import_run: ImportRunDep,
    plant: str | None = Query(None),
    vendor: str | None = Query(
        None, description="Vendor code. The literal `none` returns the lines with no vendor."
    ),
    material: str | None = Query(None),
    repair_status: str | None = Query(None, alias="status"),
    line_type: str | None = Query(
        None,
        alias="lineType",
        description=(
            "REPAIR or NEW_PURCHASE. Only meaningful while the unified "
            "register is on; with it off every line is a repair."
        ),
    ),
    overdue_only: bool = Query(False, alias="overdueOnly"),
    overdue_status: str | None = Query(
        None,
        alias="overdueStatus",
        description=(
            "OVERDUE, ON_TIME or NO_DUE_DATE; NOT_ORDERED for the repair PRs "
            "with no PO yet, when they are served"
        ),
    ),
    criticality: str | None = Query(
        None,
        description=(
            "The rating the line shows -- its material's, at its plant. The "
            "literal `none` returns the unrated lines."
        ),
    ),
    declaration_status: str | None = Query(
        None, alias="declarationStatus", description="Required, Completed, Flagged or Historical"
    ),
    assistant_use: str | None = Query(
        None,
        alias="assistantUse",
        description=(
            "AI or Non-AI -- whether the reservation assistant raised the "
            "line. Every line is Non-AI today, so AI returns an empty page "
            "until somebody uses the assistant."
        ),
    ),
    verdict: str | None = Query(
        None,
        description=(
            "The word the Session / Verdict column shows: We disagree, No "
            "concern, Awaiting price or NA. Matched "
            "case-insensitively. A line the assistant raised shows its "
            "session ID rather than a word and matches none of these -- "
            "assistantUse=AI is the filter for those."
        ),
    ),
    aging_bucket: str | None = Query(None, alias="agingBucket"),
    stage_aging_bucket: str | None = Query(
        None,
        alias="stageAgingBucket",
        description=(
            "The aging band of the days a line has spent in its current stage, "
            "where agingBucket bands the days it has been open"
        ),
    ),
    late_aging_bucket: str | None = Query(
        None,
        alias="lateAgingBucket",
        description=(
            "The aging band of the days a line is past its expected return "
            "date. Only lines past it match; a repair PR has no date (3-Nov-2026)"
        ),
    ),
    department: str | None = Query(
        None,
        description=(
            "The department that raised the repair, as the row shows it: the "
            "repair PR's EBAN.AFNAM code, else a PO line's own requisitioner "
            "when its PR was not read (3-Nov-2026)"
        ),
    ),
    raised_from: date | None = Query(
        None,
        alias="raisedFrom",
        description=(
            "Earliest raised date, inclusive (YYYY-MM-DD). Every line is "
            "dated by its requisition (EBAN.BADAT) -- the same clock daysOpen "
            "counts from. A line raised from no requisition has no raised date "
            "and is left out while either end of the window is set: it is "
            "dateless, not early or late (11-Dec-2026)."
        ),
    ),
    raised_to: date | None = Query(
        None,
        alias="raisedTo",
        description="Latest raised date, inclusive (YYYY-MM-DD). See raisedFrom.",
    ),
    quick_view: str | None = Query(
        None,
        alias="view",
        description=(
            "A quick view on top of the filters: overdue, undeclared, atVendor "
            "or notOrdered (repair PRs with no PO yet). viewCounts counts each "
            "one before it is applied."
        ),
    ),
    line_status: str = Query(
        "open",
        alias="lineStatus",
        description=(
            "open (the default), closed, or all. Open is SAP's 'Delivery "
            "completed' flag. The default is what keeps every caller that "
            "says nothing -- the Overview above all -- seeing the open-only "
            "register it saw before closed lines were listed (23-Nov-2026)."
        ),
    ),
    q: str | None = Query(
        None,
        max_length=200,
        description=(
            "Anything the row shows: material number or description, the "
            "repair line, the PO or PR number, the vendor, the reservation, "
            "or any of its three people -- by SAP user ID or by the name "
            "shown for it (9-Dec-2026)"
        ),
    ),
    sort: str | None = Query(
        None,
        description=(
            "daysOpen or -daysOpen (the minus is descending). Omitted keeps "
            "the default order: PO rows, then PRs."
        ),
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(None, alias="pageSize", ge=1),
) -> RegisterResponse:
    """Repair lines, one page at a time -- open only unless ``lineStatus`` says
    otherwise.

    Open is SAP's "Delivery completed" flag, since 19-Oct-2026. A line SAP has
    deleted or blocked is still never listed, and ``meta`` counts each kind.

    ``meta`` describes the register whatever the filters. ``facets`` are taken
    before every filter, so a screen showing one page can still offer every
    value in its dropdowns.

    Since 27-Oct-2026, while ``I8_REPAIR_REQUESTS_ENABLED`` is on, the open
    repair PRs with no PO yet follow the PO rows (``lineKind`` ``PR``). The
    ``meta`` line counts stay PO-only; it counts the PRs separately, served or
    not.
    """
    page_size = min(page_size or cfg.default_page_size, cfg.max_page_size)
    lookup = _stock_lookup(snapshot)

    lines, requests = _register_universe(snapshot, cfg)

    # Open/closed first, before the facets are taken: a dropdown offering a
    # vendor that only appears on closed lines would come back empty on the
    # open register. A repair PR with no PO has nothing SAP can have closed,
    # so "closed" empties the PR rows rather than filtering them.
    # The stored verdicts, read at most once per request and only when
    # something asks for them -- the verdict filter, or sorting on what a
    # decision would have avoided. Both need a value for every matching row
    # before the page is cut, and both must agree with the column, so they
    # share one read and one gate.
    verdict_rows_cache: dict | None = None

    def _verdict_rows() -> dict:
        nonlocal verdict_rows_cache
        if verdict_rows_cache is None:
            if not cfg.assistant_verdict_enabled:
                raw = {}
            elif import_run is not None:
                raw = register_import.all_verdicts_for(db, import_run)
            else:
                raw = verdict_store.read_all(db)
            verdict_rows_cache = {k: v for k, v in raw.items() if _served(v, cfg) is not None}
        return verdict_rows_cache

    wanted_line_status = (line_status or "open").strip().lower()
    if wanted_line_status not in {"open", "closed", "all"}:
        raise HTTPException(
            # A bare 422, as elsewhere here: Starlette renamed the constant.
                status_code=422,
            detail=f"lineStatus must be open, closed or all -- not {line_status!r}",
        )
    if wanted_line_status == "open":
        lines = tuple(line for line in lines if line.line_status == OPEN)
    elif wanted_line_status == "closed":
        lines = tuple(line for line in lines if line.line_status == CLOSED)
        requests = ()

    facets = register_facets(
        lines, cfg, lambda row: _criticality_of(row, lookup), requests=requests
    )

    if line_type:
        wanted_type = line_type.strip().upper()
        if wanted_type not in LINE_TYPES:
            raise HTTPException(
                # A bare 422, as elsewhere here: Starlette renamed the constant.
                status_code=422,
                detail=f"lineType must be one of {', '.join(LINE_TYPES)} -- not {line_type!r}",
            )
        lines = tuple(line for line in lines if line.line_type == wanted_type)
        # Until 9-Dec-2026 every PR row was a repair, so asking for new
        # purchases simply emptied them. Both halves are served now, so each
        # row is matched on its own document type -- the same test the mapper
        # uses to decide what the row says it is.
        requests = tuple(
            r
            for r in requests
            if (
                REPAIR
                if getattr(r, "document_type", None) == cfg.repair_pr_doc_type
                else NEW_PURCHASE
            )
            == wanted_type
        )

    if plant:
        lines = tuple(line for line in lines if line.plant == plant)
        requests = tuple(r for r in requests if r.plant == plant)
    if vendor:
        wanted_vendor = vendor.strip()
        if wanted_vendor.lower() == "none":
            lines = tuple(line for line in lines if not line.vendor)
        else:
            lines = tuple(line for line in lines if line.vendor == wanted_vendor)
            requests = ()
    if material:
        key = normalise(material)
        lines = tuple(line for line in lines if line.material_id == key)
        requests = tuple(r for r in requests if r.material_id == key)
    if repair_status:
        lines = tuple(line for line in lines if line.repair_status == repair_status)
        if repair_status != PR_RAISED:
            requests = ()
    if aging_bucket:
        lines = tuple(line for line in lines if line.aging_bucket == aging_bucket)
        requests = tuple(r for r in requests if r.aging_bucket == aging_bucket)
    if overdue_only:
        lines = tuple(line for line in lines if line.is_overdue)
        requests = ()
    if overdue_status:
        wanted_overdue = overdue_status.strip().upper()
        lines = tuple(line for line in lines if line.overdue_status == wanted_overdue)
        if wanted_overdue != NOT_ORDERED:
            requests = ()
    if criticality:
        # The rating the row shows, at the line's own plant. This used to
        # match any plant's rating for the material, so a filter could return
        # rows whose Criticality cell said something else.
        wanted_rating = criticality.strip().upper()
        if wanted_rating == "NONE":
            lines = tuple(line for line in lines if not _criticality_of(line, lookup))
            requests = tuple(r for r in requests if not _criticality_of(r, lookup))
        else:
            lines = tuple(
                line
                for line in lines
                if (_criticality_of(line, lookup) or "").upper() == wanted_rating
            )
            requests = tuple(
                r for r in requests if (_criticality_of(r, lookup) or "").upper() == wanted_rating
            )
    if declaration_status:
        wanted_declaration = declaration_status.strip().lower()
        lines = tuple(
            line
            for line in lines
            if _declaration_status_of(line, view).lower() == wanted_declaration
        )
        requests = tuple(
            r for r in requests if _request_declaration_status(r, view).lower() == wanted_declaration
        )
    if assistant_use:
        # Matched case-insensitively against the served words, so "non-ai" from
        # a hand-typed URL works like the "Non-AI" the chip sends.
        wanted_use = assistant_use.strip().lower()
        if wanted_use not in {u.lower() for u in ASSISTANT_USES}:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"assistantUse must be one of {', '.join(sorted(ASSISTANT_USES))} "
                    f"-- not {assistant_use!r}"
                ),
            )
        lines = tuple(line for line in lines if _assistant_use_of(line, view).lower() == wanted_use)
        requests = tuple(
            r for r in requests if _request_assistant_use(r, view).lower() == wanted_use
        )
    if verdict:
        # Case-insensitively against the served words, as assistantUse above:
        # "na" from a hand-typed URL works like the "NA" the chip sends.
        wanted_verdict = verdict.strip().lower()
        if wanted_verdict not in {w.lower() for w in VERDICT_FILTER_WORDS}:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"verdict must be one of {', '.join(VERDICT_FILTER_WORDS)} "
                    f"-- not {verdict!r}"
                ),
            )
        # The whole verdict table in ONE query, read here rather than on the
        # page. Every row's word has to be known before the page is cut, or
        # the filter would narrow the 25 rows a page already holds and call
        # the other twelve thousand filtered out -- the same mistake the sort
        # below is written the way it is to avoid.
        #
        # Only when the filter is actually used: an unfiltered register still
        # reads verdicts by key, for its page alone, and pays nothing for this.
        # Through the same gate the column uses, or the filter would offer a
        # verdict the row no longer shows.
        stored = _verdict_rows()
        lines = tuple(
            line for line in lines if _row_verdict_word(line, stored).lower() == wanted_verdict
        )
        requests = tuple(
            r for r in requests if _row_verdict_word(r, stored).lower() == wanted_verdict
        )
    if stage_aging_bucket:
        bands = cfg.aging_band_boundaries_list
        lines = tuple(
            line
            for line in lines
            if band_of(line.days_in_current_stage, bands) == stage_aging_bucket
        )
        # Nothing has moved since the PR was raised: its stage is as old as it.
        requests = tuple(r for r in requests if band_of(r.days_open, bands) == stage_aging_bucket)
    if late_aging_bucket:
        bands = cfg.aging_band_boundaries_list
        lines = tuple(
            line
            for line in lines
            if line.days_remaining is not None
            and line.days_remaining < 0
            and band_of(-line.days_remaining, bands) == late_aging_bucket
        )
        # Nothing is ordered on a PR, so there is no date to be past.
        requests = ()
    if raised_from or raised_to:
        if raised_from and raised_to and raised_from > raised_to:
            raise HTTPException(
                # A bare 422, as elsewhere here: Starlette renamed the constant.
                status_code=422,
                detail=(
                    f"raisedFrom ({raised_from.isoformat()}) is after raisedTo "
                    f"({raised_to.isoformat()}): that window holds nothing."
                ),
            )
        # A PO row is dated by its own creation date, a PR row by the PR date
        # -- which is what each one's "days open" already counts from, so the
        # window agrees with the column beside it.
        lines = tuple(line for line in lines if _raised_in(line.raised_at, raised_from, raised_to))
        requests = tuple(r for r in requests if _raised_in(r.requested_on, raised_from, raised_to))
    if department:
        wanted_department = department.strip()
        lines = tuple(line for line in lines if (line_department(line) or "").strip() == wanted_department)
        requests = tuple(r for r in requests if (r.department or "").strip() == wanted_department)
    if q and q.strip():
        needle = q.strip().lower()
        # Everything the row SHOWS, not just its numbers (9-Dec-2026). The
        # people columns arrived on 7-Dec and were unsearchable: a reader
        # could see who wanted a unit and had no way to find their other
        # repairs. Vendor and reservation went the same way -- both are on
        # screen, neither was looked through, so typing a vendor's name found
        # nothing while its rows sat in front of the reader.
        #
        # Each person is matched by SAP's user ID AND by the name the screen
        # prints for it: the ID is what SAP holds, the name is what the reader
        # can see to type.
        lines = tuple(
            line
            for line in lines
            if _matches(
                needle,
                line.material_id,
                line.description,
                f"{line.purchasing_document}-{line.item}",
                f"{line.purchasing_document}/{line.item}",
                (f"{line.pr_number}/{line.pr_item}" if line.pr_item else line.pr_number),
                line.vendor,
                line.vendor_name,
                line.reservation,
                *_person_fields(
                    getattr(line, "reservation_goods_recipient", None),
                    getattr(line, "reservation_created_by", None),
                    getattr(line, "pr_created_by", None),
                ),
            )
        )
        requests = tuple(
            r
            for r in requests
            if _matches(
                needle,
                r.material_id,
                r.description,
                r.row_id,
                f"{r.purchase_requisition}/{r.item}",
                # No vendor on a PR with no PO: nobody has been chosen yet.
                r.reservation,
                *_person_fields(
                    getattr(r, "reservation_goods_recipient", None),
                    getattr(r, "reservation_created_by", None),
                    getattr(r, "created_by", None),
                ),
            )
        )

    # The quick views: what the screen's preset buttons select, counted over
    # the filtered lines before one of them is applied. A PR row is in its own
    # and, since 27-Oct-2026, "undeclared": nothing is ordered, so nothing is
    # overdue or at the vendor, but it can be declared on.
    # "Undeclared" is Required only -- Historical is not waiting, and Flagged
    # has its declaration. The PO tests below see PO lines only.
    # "Overdue" and "At vendor" ask where a repair has got to, so both are put
    # to OPEN lines only (23-Nov-2026). A closed line keeps the promised date
    # it was given and the stage it last reached, and on the closed register
    # that made the quick views read "Overdue 5,019" and "At vendor 3,103" --
    # of work that is finished. Same rule as RegisterStats.overdue_lines.
    view_tests = {
        "overdue": lambda line: line.line_status == OPEN and line.overdue_status == "OVERDUE",
        "undeclared": lambda line: _declaration_status_of(line, view) == "Required",
        "atVendor": lambda line: line.line_status == OPEN and line.repair_status == "At Vendor",
        "notOrdered": lambda line: False,
    }
    view_counts = RegisterViewCounts(
        all=len(lines) + len(requests),
        overdue=sum(1 for line in lines if view_tests["overdue"](line)),
        undeclared=sum(1 for line in lines if view_tests["undeclared"](line))
        + sum(1 for r in requests if _request_declaration_status(r, view) == "Required"),
        at_vendor=sum(1 for line in lines if view_tests["atVendor"](line)),
        not_ordered=len(requests),
    )
    if quick_view:
        test = view_tests.get(quick_view)
        if test is None:
            raise HTTPException(
                # A bare 422, as elsewhere here: Starlette renamed the constant.
                status_code=422,
                detail=f"Unknown view {quick_view!r}; use one of {', '.join(view_tests)}.",
            )
        lines = tuple(line for line in lines if test(line))
        if quick_view == "undeclared":
            requests = tuple(r for r in requests if _request_declaration_status(r, view) == "Required")
        elif quick_view != "notOrdered":
            requests = ()

    # PO rows first, then the PRs in the snapshot's order (PR date, number,
    # item), so a page boundary falls the same way on every request.
    rows: tuple[RepairLine | RepairRequest, ...] = (*lines, *requests)

    # Sorting happens HERE, over every matching row, never over the page. The
    # register is paged on the server, so sorting the 25 rows a page already
    # holds would order each page against itself and call it sorted.
    if sort:
        wanted = sort.strip()
        descending = wanted.startswith("-")
        field = wanted.lstrip("-")
        if field not in SORTABLE_FIELDS:
            raise HTTPException(
                # A bare 422, as elsewhere here: Starlette renamed the constant.
                status_code=422,
                detail=f"sort must be one of {', '.join(sorted(SORTABLE_FIELDS))}, "
                f"optionally with a leading '-' -- not {sort!r}",
            )
        if field == "avoidedValue":
            # Needs a value for EVERY matching row before the page is cut, for
            # the same reason the verdict filter does -- sorting the 25 rows a
            # page already holds would order each page against itself.
            judged = _verdict_rows()
            rows = _sorted_rows(
                rows,
                descending=descending,
                value_of=lambda row: _row_avoided_value(row, judged),
            )
        else:
            rows = _sorted_rows(
                rows,
                descending=descending,
                value_of=_days_open_of,
                # A closed line after every open one (7-Dec-2026).
                group_of=lambda row: getattr(row, "line_status", None) == CLOSED,
            )

    page_rows, total = _paginate(rows, page, page_size)
    return RegisterResponse(
        items=_with_verdicts(
            db,
            _with_session_references(
                db,
                [
                    _request_chain(row, cfg, lookup, view=view)
                    if isinstance(row, RepairRequest)
                    else _chain(row, cfg, lookup, view)
                    for row in page_rows
                ],
            ),
            cfg,
            import_run=import_run,
        ),
        page=page,
        page_size=page_size,
        total=total,
        meta=register_meta(snapshot.register_stats, cfg),
        facets=facets,
        reference_date=snapshot.reference_date,
        view_counts=view_counts,
    )


@router.get(
    "/register/{document}/{item}",
    response_model=RepairDetail,
    summary="One repair line, with its full lifecycle timeline",
)
def get_repair_line(
    document: str,
    item: str,
    db: DbDep,
    snapshot: SnapshotDep,
    cfg: SettingsDep,
    view: AttestationViewDep,
    import_run: ImportRunDep,
) -> RepairDetail:
    """One register row and its timeline.

    ``document`` ``PR-{BANFN}`` names an open repair PR with no PO yet -- the
    register row id split at its last hyphen. Served only while
    ``I8_REPAIR_REQUESTS_ENABLED`` is on; otherwise, or for a PR that is not
    open, 404 like any unknown line.
    """
    if document.upper().startswith(_REQUEST_PREFIX):
        request = (
            snapshot.request(document[len(_REQUEST_PREFIX) :].strip(), _item_key(item))
            if cfg.repair_requests_enabled
            else None
        )
        if request is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No open repair request {document}/{item}.",
            )
        return RepairDetail(
            line=_with_verdicts(
                db,
                _with_session_references(
                    db, [_request_chain(request, cfg, _stock_lookup(snapshot), view=view)]
                ),
                cfg,
                import_run=import_run,
            )[0],
            timeline=request_timeline(
                request,
                snapshot.reference_date,
                getattr(view.coverage, "requests_covered", {}).get(request.key),
                getattr(view.coverage, "request_links", {}).get(request.key),
                _reference_typed(snapshot, request.purchase_requisition, request.item),
            ),
            material_history=material_history(
                snapshot.history_for_material(request.material_id, plant=request.plant)
            ),
        )

    line = snapshot.line(document, item)
    if line is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No repair line {document}/{item} in this extract.",
        )
    return RepairDetail(
        line=_with_verdicts(
            db,
            _with_session_references(db, [_chain(line, cfg, _stock_lookup(snapshot), view)]),
            cfg,
            import_run=import_run,
        )[0],
        timeline=timeline(
            line,
            snapshot.reference_date,
            view.coverage.covered.get(line.key),
            getattr(view.coverage, "links", {}).get(line.key),
            _reference_typed(snapshot, line.pr_number, line.pr_item),
        ),
        material_history=material_history(
            snapshot.history_for_material(line.material_id, plant=line.plant)
        ),
    )


# No vendor turnaround route since 19-Oct-2026. It was dispatch to goods
# receipt over completed repairs; the register no longer lists closed lines or
# reads goods receipts, and the figure measured posting practice anyway -- stores
# post the 541 on the day of the receipt on about 90% of repairs.


# --- W5.3: declarations ---------------------------------------------------------
#
# Read-only since 3-Nov-2026: a declaration is recorded only in the assistant
# (app.assistant.turns), never from an I08 screen. POST /api/i8/attestations,
# which recorded and amended one, went with the screens' declare buttons.


@router.get(
    "/attestations",
    response_model=AttestationResponse,
    summary="Recorded attestations, newest first",
)
def get_attestations(
    db: DbDep,
    cfg: SettingsDep,
    material_id: str | None = Query(
        None, alias="materialId", description="Material number, padded or not"
    ),
    plant: str | None = Query(None, description="Plant code, e.g. 1300"),
    current_only: bool = Query(
        False,
        alias="currentOnly",
        description=(
            "Hide attestations that a later amendment replaced. Off by default: "
            "the superseded rows are the audit history"
        ),
    ),
) -> AttestationResponse:
    rows = find_attestations(
        db,
        material_id=material_id,
        plant=plant,
        include_superseded=not current_only,
    )

    # Reverse index built once rather than a query per row.
    superseded_by = {r.supersedes: r.id for r in rows if r.supersedes}
    # The snapshot already built, never one built for this: the declaration
    # form reads this endpoint for its fault categories, and should not sit
    # through a cold start for a label. Without one, the number shows alone.
    descriptions = material_descriptions(cached_snapshot(), (r.material_id for r in rows))

    return AttestationResponse(
        items=[
            attestation_item(
                r,
                cfg,
                superseded_by=superseded_by.get(r.id),
                description=descriptions.get(r.material_id),
            )
            for r in rows
        ],
        total=len(rows),
        # Served with the data so a form does not hard-code VZI's vocabulary.
        fault_categories=list(cfg.fault_category_list),
    )


@router.get(
    "/declarations",
    response_model=DeclarationResponse,
    summary="The condition-to-repair declaration queue",
)
def get_declarations(
    view: AttestationViewDep,
    snapshot: SnapshotDep,
    cfg: SettingsDep,
    plant: str | None = Query(None, description="Plant code, e.g. 1300"),
    vendor: str | None = Query(None, description="Vendor code, as `facets.vendors` lists it"),
    repair_status: str | None = Query(
        None,
        alias="repairStatus",
        description="Where the repair stands -- PO Issued or At Vendor",
    ),
    q: str | None = Query(
        None,
        max_length=200,
        description="Material number or description, repair line or requisition",
    ),
    status_filter: str | None = Query(
        None,
        alias="status",
        description="Required, Completed, Flagged or Historical",
    ),
    outstanding_only: bool = Query(
        False,
        alias="outstandingOnly",
        description="Only rows wanting attention -- Required and Flagged",
    ),
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, alias="pageSize", ge=1),
) -> DeclarationResponse:
    """One row per repair line: was the part assessed before it was sent away.

    The meta counts are over everything matching the filters, not over the page
    -- a queue that says "12" when it means "12 on this page" is worse than no
    number at all.

    ``facets`` are not: they are taken after ``status`` and ``outstandingOnly``,
    which choose what kind of row is listed, and before the filters a screen's
    dropdowns and search box set. A screen showing one page of thousands
    cannot build its dropdowns from the rows it holds.
    """
    rows = view.declarations

    if status_filter:
        wanted = status_filter.strip().lower()
        rows = tuple(r for r in rows if r.status.lower() == wanted)
    if outstanding_only:
        rows = tuple(r for r in rows if r.is_outstanding)

    facets = declaration_facets(rows, cfg)

    if plant:
        rows = tuple(r for r in rows if r.plant == plant)
    if vendor:
        wanted_vendor = vendor.strip()
        rows = tuple(r for r in rows if r.vendor == wanted_vendor)
    if repair_status:
        wanted_repair = repair_status.strip().lower()
        rows = tuple(r for r in rows if (r.repair_status or "").lower() == wanted_repair)
    if q and q.strip():
        needle = q.strip().lower()
        rows = tuple(
            r
            for r in rows
            if _matches(needle, r.material_id, r.description, r.related_repair_id, r.pr_number)
        )

    size = min(page_size or cfg.default_page_size, cfg.max_page_size)
    items, total = _paginate(rows, page, size)

    return DeclarationResponse(
        items=[declaration_item(r, cfg) for r in items],
        page=page,
        page_size=size,
        total=total,
        meta=declaration_meta(rows, view.coverage.window_days),
        facets=facets,
        reference_date=snapshot.reference_date,
    )


# No exception queue since 3-Nov-2026: GET /api/i8/exceptions, /exceptions/{id},
# POST /exceptions/{id}/events and GET /api/i8/notifications were removed with
# the screen. Overdue repairs are shown on the register.


# --- W5.5: coding candidates -----------------------------------------------


def _parse_sources(raw: str | None) -> tuple[str, ...] | None:
    """A comma-separated ``sources`` query into the tuple the screen wants.

    None means "take the configured default", which is not the same as an
    empty list. An unrecognised name raises rather than being dropped: a typo
    in a query string is a caller's mistake and should be told to them, unlike
    a typo in a deployment setting, which must never stop the app from
    starting.
    """
    if raw is None:
        return None
    names = tuple(part.strip().upper() for part in raw.split(",") if part.strip())
    known = {s.value for s in CandidateSource}
    unknown = [n for n in names if n not in known]
    if unknown or not names:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unknown coding-candidate source(s): {', '.join(unknown) or '(none given)'}. "
                f"Valid: {', '.join(sorted(known))}."
            ),
        )
    # De-duplicated, order preserved: PO,PO,PR is one PO read, not two.
    seen: list[str] = []
    for name in names:
        if name not in seen:
            seen.append(name)
    return tuple(seen)


@router.get(
    "/coding-candidates",
    response_model=CodingCandidateResponse,
    summary="Materials whose PO text says repair but whose number does not",
)
def get_coding_candidates(
    db: DbDep,
    snapshot: SnapshotDep,
    cfg: SettingsDep,
    screen: bool = Query(
        False,
        description=(
            "Run the LANGUAGE JUDGEMENT as well. Off by default because it is "
            "one model call per material -- 41 materials took 246 seconds "
            "against live gpt-4o. With it off no model is called, but verdicts "
            "already on record are still served: a material comes back "
            "UNSCREENED only when nothing has ever judged its current text"
        ),
    ),
    limit: int | None = Query(
        None,
        ge=1,
        description=(
            "Screen at most this many materials. Use it to demonstrate the "
            "model pass in seconds rather than minutes; the response reports "
            "wasTruncated so a partial run cannot read as a complete one"
        ),
    ),
    verdict: str | None = Query(
        None, description="MISCODED_REPAIRABLE, CONSUMABLE_FOR_REPAIR, ..."
    ),
    actionable_only: bool = Query(
        False,
        alias="actionableOnly",
        description="Only MISCODED_REPAIRABLE and UNCLEAR -- the rows worth reading",
    ),
    sources: str | None = Query(
        None,
        description=(
            "Which free-text sources to read, comma separated: PO (EKPO.TXZ01), "
            "PR (EBAN.TXZ01), MOVEMENT (MSEG.SGTXT). Defaults to "
            "I8_CODING_CANDIDATE_SOURCES. MOVEMENT is off by default because "
            "nobody has measured whether it finds anything PO and PR text do "
            "not -- a 541 is already a part on its way to repair, so its "
            "comments sit mostly on materials that ARE 80-series. Pass "
            "sources=PO,PR,MOVEMENT and compare meta.linesBySource to settle it"
        ),
    ),
    corroborated_only: bool = Query(
        False,
        alias="corroboratedOnly",
        description=(
            "Only candidates with an 80-series TWIN carrying identical text. "
            "These are provable from the data rather than argued from language"
        ),
    ),
    meets_confidence_threshold_only: bool = Query(
        False,
        alias="meetsConfidenceThresholdOnly",
        description=(
            "Only candidates whose model confidence clears "
            "I8_CODING_CANDIDATE_CONFIDENCE_THRESHOLD. Nothing is ever hidden "
            "by default -- this only narrows the list when asked"
        ),
    ),
) -> CodingCandidateResponse:
    """A material is repairable only if somebody typed an 80-series number.

    Nothing in SAP marks it, so when it is missed the part becomes invisible to
    everything I08 builds -- and when it wears out, somebody buys a new one.
    This finds those.

    **Read `meta` before the items.** It says how many lines were screened, how
    many were dropped for having no material number at all, whether a limit
    truncated the run, and -- crucially -- WHICH PROVIDER answered. A `provider`
    of `stub` means no model judged anything and every verdict is UNSCREENED.
    """
    wanted = _parse_sources(sources)
    result = get_coding_screen(
        db,
        snapshot,
        cfg,
        use_model=screen,
        limit=limit,
        sources=wanted,
        # Asking for the model is an explicit act, so it runs rather than being
        # answered from the last run's cache. It is not wasted work: verdicts
        # already on record are still reused, so only the materials nothing has
        # judged -- including any the provider failed on last time, which are
        # never stored -- reach the model. Without this the button returned the
        # earlier run in 0.15 s and retried nothing (prod, 6-Nov-2026).
        refresh=screen,
    )
    items = result.candidates

    if verdict:
        wanted = verdict.strip().upper()
        items = tuple(c for c in items if c.verdict == wanted)
    if actionable_only:
        items = tuple(c for c in items if c.is_actionable)
    if corroborated_only:
        items = tuple(c for c in items if c.is_corroborated)
    if meets_confidence_threshold_only:
        items = tuple(
            c
            for c in items
            if meets_confidence_threshold(
                c.confidence, cfg.coding_candidate_confidence_threshold
            )
        )

    return CodingCandidateResponse(
        items=[coding_candidate_item(c, cfg) for c in items],
        total=len(items),
        # Meta describes the whole screen, never the filtered view: "how much of
        # the free text was searched" must not change because somebody asked for
        # one verdict.
        meta=coding_candidate_meta(result.stats),
    )


# --- Diagnostics -----------------------------------------------------------


@router.get(
    "/status",
    response_model=FreshnessResponse,
    summary="How current the I08 screens are",
)
def get_freshness(db: Session = Depends(get_db)) -> FreshnessResponse:
    """When the data on the I08 screens was loaded, and how far it reaches.

    Takes ``db``, NOT ``SnapshotDep``. Every I08 screen asks for this on page
    view, and a route that waits for the snapshot would 503 for the ~90s a
    build takes -- removing the freshness note from every screen at the one
    moment it is worth reading. ``builtAt`` is null and ``buildingSince`` set
    while that is happening, which is what the screen says instead.
    """
    state = freshness(db)
    return FreshnessResponse(
        reference_date=state.reference_date,
        loaded_at=state.loaded_at,
        newest_loaded_at=state.newest_loaded_at,
        tables=[
            SourceTableLoad(table=t.table, loaded_at=t.loaded_at) for t in state.tables
        ],
        coverage_to=state.coverage_to,
        built_at=state.built_at,
        building_since=state.building_since,
    )


@router.get(
    "/snapshot",
    response_model=SnapshotInfo,
    summary="What the register and universe currently hold, and the rules in force",
)
def get_snapshot_info(snapshot: SnapshotDep, cfg: SettingsDep) -> SnapshotInfo:
    """Every headline count in one place, with the settings that produced them.

    Exists so a surprising number in the UI can be traced to a setting without
    reading the deployment, and so the UAT pack can quote figures that are
    reproducible rather than remembered.
    """
    return SnapshotInfo(
        reference_date=snapshot.reference_date,
        built_at=snapshot.built_at,
        build_seconds=snapshot.build_seconds,
        source_loaded_at=snapshot.source_loaded_at,
        repair_register=register_meta(snapshot.register_stats, cfg),
        universe=universe_meta(snapshot.universe_stats),
        rules={
            "seriesPrefixes": cfg.series_prefixes,
            "materialNumberLength": cfg.material_number_length,
            "repairItemCategory": cfg.repair_item_category,
            "repairDocType": cfg.repair_doc_type,
            # Left out of the register since 21-Oct-2026: an RFQ orders nothing.
            "rfqDocType": cfg.rfq_doc_type,
            # What "open" means since 19-Oct-2026 -- SAP's rule, not ours.
            "openLineRule": (
                f"EKPO.ELIKZ not '{cfg.delivery_completed_indicator}' (delivery "
                f"completed), EKPO.LOEKZ not '{cfg.po_deleted_indicator}' "
                f"(deleted) or '{cfg.po_blocked_indicator}' (blocked)"
            ),
            "overdueGraceDays": cfg.overdue_grace_days,
            # The shared W3.4 source that actually answered, not an I08
            # setting -- I08 has not owned this since 15-Sep. A fallback chain
            # reports as "zzcritic+zmm065", which is the point: the name says
            # what really served the tiers.
            "criticalitySource": get_criticality_source().name,
            "referenceDate": cfg.reference_date or "(today)",
            "attestationWindowDays": cfg.attestation_window_days,
            "attestationCutoverDate": cfg.attestation_cutover_date or "(not set)",
            # Where the lead-time benchmark comes from and what it is measured
            # between. Echoed as prose because the answer is a ruling, not a
            # number: it is the same field and the same span Initiative 07 uses,
            # and the two must not drift apart unnoticed.
            "leadTimeSource": "MARC.PLIFZ (calendar days, PO to received)",
            "leadTimeGraceDays": 0,
            "faultCategories": ", ".join(cfg.fault_category_list),
            "repairLanguage": ", ".join(cfg.repair_language_list),
            # The current band labels, not the raw day boundaries -- the
            # frontend needs names to render, not the arithmetic that produced
            # them. See app.initiatives.i8.aging.bucket_labels.
            "agingBands": ", ".join(bucket_labels(cfg.aging_band_boundaries_list)),
            "codingCandidateConfidenceThreshold": cfg.coding_candidate_confidence_threshold,
            # Since 27-Oct-2026: whether the open repair PRs with no PO yet are
            # served, and the rule that finds them -- always built, so the
            # meta counts them either way.
            "repairRequestsEnabled": cfg.repair_requests_enabled,
            "openRepairRequestRule": (
                f"a repair-order line (RESB.BWART '{cfg.repair_reservation_movement_type}') "
                f"names the PR; the PR item is not deleted (EBAN.LOEKZ not "
                f"'{cfg.requisition_deleted_indicator}'); no live PO points to it; and "
                f"one such line is neither deleted (RESB.XLOEK not "
                f"'{cfg.reservation_deleted_indicator}') nor final-issued (RESB.KZEAR "
                f"not '{cfg.reservation_final_issue_indicator}')"
            ),
            # Since 27-Oct-2026: where usable vs damaged stock is read from,
            # and which conditions count as which. The stock on hand stays
            # the MARD total either way.
            "stockConditionSource": cfg.stock_condition_source,
            "usableStockConditions": ", ".join(cfg.usable_stock_condition_list),
            "damagedStockConditions": ", ".join(cfg.damaged_stock_condition_list),
            # Since 27-Oct-2026: whether the assistant gives the need-date
            # line (off until SAP confirms how MRP treats an open repair PO).
            "needDateAdviceEnabled": cfg.need_date_advice_enabled,
            # I8_COMPLETE_FLOW_ENABLED was retired on 3-Nov-2026: always true,
            # still served for a frontend deployed before that release.
            "completeFlowEnabled": True,
        },
    )


@router.get(
    "/register/verdict-summary",
    response_model=RegisterVerdictSummary,
    summary="The Repair Register's four cards, over the whole register",
)
def get_register_verdict_summary(
    db: DbDep, snapshot: SnapshotDep, cfg: SettingsDep
) -> RegisterVerdictSummary:
    """What the assistant has been worth across every 80-series line.

    Separate from ``/register`` and NOT narrowed by its filters (user,
    15-Dec-2026): Initiative 13's ledger cards are fixed prod totals for the
    same reason. A card that moved with every plant or vendor filter would be
    read as a per-plant saving, which is not a number anybody has signed off.

    Its own route rather than a block on the register response, so a filter
    change redraws the table without re-reading the verdict table, and so the
    cards can be cached independently of a paged list.

    Every figure comes from the same two helpers the Verdict column uses --
    :func:`_verdict_word` and :func:`_avoided_value` -- so a card can never
    say something the column below it would not.
    """
    lines, requests = _register_universe(snapshot, cfg)
    total_lines = len(lines) + len(requests)
    cutover = cfg.assistant_verdict_cutover

    if not cfg.assistant_verdict_enabled:
        # The switch is off. The screen gets the one figure that is true
        # anyway and is told not to draw the verdict pair -- a confident
        # "0 saved" would be a claim we have not earned.
        #
        # ``DbDep``, not ``OptionalDbDep``: this route reads the same table
        # the register's Verdict column reads, so a database it cannot open
        # must fail the request rather than answer "nothing saved". The screen
        # treats a failure as "no cards", which is the honest outcome.
        return RegisterVerdictSummary(
            enabled=False,
            total_lines=total_lines,
            with_session=0,
            judged=0,
            disagree=0,
            no_concern=0,
            awaiting_price=0,
            nothing_to_say=0,
            with_saving=0,
            saving_value=None,
            cutover=cutover,
        )

    # One read of the verdict table, filtered by this environment's cutover
    # exactly as the register's own filter is.
    rows = [row for row in verdict_store.read_all(db).values() if _served(row, cfg) is not None]

    counts = Counter(_verdict_word(row) for row in rows)
    with_session = sum(1 for row in rows if row.session_id)

    savings = [v for v in (_avoided_value(row) for row in rows) if v is not None]
    dates = sorted(row.raised_on for row in rows if row.raised_on is not None)

    return RegisterVerdictSummary(
        enabled=True,
        total_lines=total_lines,
        with_session=with_session,
        # Judged = every stored row this environment serves, the assistant's
        # own included: the card under it says how they split.
        judged=len(rows),
        disagree=counts[VERDICT_WORDS["QUESTIONED"]],
        no_concern=counts[VERDICT_WORDS["NO_CONCERN"]],
        awaiting_price=counts[VERDICT_AWAITING_PRICE],
        nothing_to_say=counts[VERDICT_NOTHING_TO_SAY],
        with_saving=len(savings),
        # None, not 0, where nothing carries a figure: "we have not priced
        # anything" and "we priced it at nothing" are different statements.
        saving_value=sum(savings) if savings else None,
        cutover=cutover,
        judged_from=dates[0] if dates else None,
        judged_to=dates[-1] if dates else None,
    )


@router.get(
    "/coding-candidates/unscreened",
    response_model=CodingUnscreenedResponse,
    summary="How many repair candidates wait for the AI screen",
)
def get_coding_unscreened(db: OptionalDbDep, cfg: SettingsDep) -> CodingUnscreenedResponse:
    """The count the Repair Candidates page shows as "not screened yet", read
    off the screen already built for that page (4-Nov-2026). Null when none is
    built: this answers on every page for the menu's badge, so it never builds
    the screen, which takes seconds the first time after a data reload.

    ``db`` is for the verdict-table check only -- one aggregate -- so the badge
    cannot keep offering rows another worker has already judged."""
    return CodingUnscreenedResponse(unscreened=peek_unscreened_count(cfg, db=db))


@router.get(
    "/features",
    response_model=FeaturesResponse,
    summary="Which I08 features this backend serves",
)
def get_features() -> FeaturesResponse:
    """Always "on" since 3-Nov-2026, when the complete-flow switch was retired.

    Kept for a frontend deployed before that release, which reads it before it
    renders and treats a missing route as "off". Remove once both are live.
    """
    return FeaturesResponse(complete_flow_enabled=True)


# --- W7.2 / FR-6: the repairable-unit rule, on its own ---------------------
#
# Exposed separately from the assistant so the rule is demoable and testable
# without a conversation, and so the frontend can ask the question directly on
# a register screen. A GET -- it decides nothing and records nothing.


@router.get(
    "/repairable-unit",
    response_model=RepairableUnitResponse,
    summary="FR-6: does a repairable unit already exist for this material?",
)
def get_repairable_unit(
    snapshot: SnapshotDep,
    cfg: SettingsDep,
    material: Annotated[str, Query(description="Material number, padded or stripped")],
    plant: Annotated[str | None, Query(description="Plant code. Omitted means every plant.")] = None,
) -> RepairableUnitResponse:
    """Whether a repairable unit is on the shelf or coming back from repair.

    ``today`` is the snapshot's reference date rather than the wall clock, so
    the overdue counts here agree with the register screen beside it. That is
    the right trade on a frozen July extract; when the source becomes live it
    is ``get_snapshot``'s caching that has to change, not this route.

    Open repair PRs count only while ``I8_REPAIR_REQUESTS_ENABLED`` is on, as
    in the assistant (since 27-Oct-2026), so the two cannot disagree.
    """
    verdict = assess_repairable_unit(
        material_id=material,
        plant=plant,
        universe_rows=snapshot.universe,
        repair_lines=snapshot.lines,
        today=snapshot.reference_date,
        repair_requests=snapshot.repair_requests if cfg.repair_requests_enabled else None,
        department_name=department_name,
    )
    return RepairableUnitResponse(
        material_id=verdict.material_id,
        plant=verdict.plant,
        is_repairable_material=verdict.is_repairable_material,
        exists=verdict.exists,
        sources=[source.value for source in verdict.sources],
        stock_on_hand=verdict.stock_on_hand,
        stock_is_unknown=verdict.stock_is_unknown,
        stock_locations=verdict.stock_locations,
        open_repair_lines=verdict.open_repair_lines,
        quantity_under_repair=verdict.quantity_under_repair,
        soonest_due_date=verdict.soonest_due_date,
        overdue_lines=verdict.overdue_lines,
        headline=verdict.headline,
        caveats=list(verdict.caveats),
        evidence=[
            RepairEvidenceItem(
                purchasing_document=item.purchasing_document,
                item=item.item,
                quantity=item.quantity,
                raised_at=item.raised_at,
                due_date=item.due_date,
                days_overdue=item.days_overdue,
                vendor=item.vendor,
                vendor_name=item.vendor_name,
                status=item.status,
                dispatched=item.dispatched,
                dispatched_at=item.dispatched_at,
            )
            for item in verdict.evidence
        ],
        reference_date=snapshot.reference_date,
        open_repair_request_lines=verdict.open_repair_request_lines,
        request_evidence=[
            RepairRequestEvidenceItem(
                purchase_requisition=item.purchase_requisition,
                item=item.item,
                quantity=item.quantity,
                requested_at=item.requested_on,
                days_since_requested=item.days_since_requested,
                department=item.department,
                department_name=item.department_name,
                repair_order=item.repair_order,
            )
            for item in verdict.request_evidence
        ],
        usable_stock=verdict.usable_stock,
        damaged_stock=verdict.damaged_stock,
        stock_condition_known=verdict.stock_condition_known,
        stock_source=verdict.stock_source,
    )


# --- The job an assistant session was for (27-Oct-2026) --------------------


def _stripped(item: str | None) -> str:
    item = (item or "").strip()
    return item.lstrip("0") or item


def session_job_repairs(snapshot: Snapshot, session_id: str, *, requests_served: bool) -> list[SessionJobRepair]:
    """The repair PRs -- and the PO lines ordered from them -- whose repair
    order's line text names this session (snapshot.repair_references). A PR
    is listed only while the register serves PR rows, so its link opens."""
    named = {
        (banfn, _stripped(bnfpo))
        for banfn, bnfpo, sid, _ in getattr(snapshot, "repair_references", ())
        if sid == session_id
    }
    if not named:
        return []
    repairs = [
        SessionJobRepair(
            row_id=f"{line.purchasing_document}-{line.item}",
            type="PO",
            document=line.purchasing_document,
            item=line.item,
            status=line.repair_status,
        )
        for line in snapshot.lines
        if line.pr_number and (line.pr_number, _stripped(line.pr_item)) in named
    ]
    if requests_served:
        repairs += [
            SessionJobRepair(
                row_id=request.row_id,
                type="PR",
                document=request.purchase_requisition,
                item=request.item,
                status=PR_RAISED,
            )
            for request in snapshot.repair_requests
            if (request.purchase_requisition, _stripped(request.item)) in named
        ]
    return repairs


@router.get(
    "/sessions/{session_id}/job",
    response_model=SessionJobResponse,
    summary="The job an assistant session was for: its reservation, 261/262, and repairs",
)
def get_session_job(
    session_id: str, snapshot: SnapshotDep, cfg: SettingsDep, db: DbDep
) -> SessionJobResponse:
    """Read from the snapshot only: the job's reservation lines and their
    movements were narrowed and read at build time (session_jobs.py), so this
    route runs no SAP query at all -- one lookup that the session exists."""
    from app.initiatives.i13.session_link import load_sessions

    if not load_sessions(db, [session_id]):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such assistant session.")
    reservations = [
        SessionJobReservation(
            reservation=job.reservation,
            item=job.item,
            order=job.order,
            material=job.material,
            plant=job.plant,
            quantity=job.quantity,
            requirement_date=job.requirement_date,
            issued=[JobMovementItem(posted_on=m.posted_on, quantity=m.quantity) for m in job.issued],
            returned=[JobMovementItem(posted_on=m.posted_on, quantity=m.quantity) for m in job.returned],
        )
        for job in getattr(snapshot, "session_jobs", ())
        if job.session_id == session_id
    ]
    return SessionJobResponse(
        session_id=session_id,
        reservations=reservations,
        repairs=session_job_repairs(snapshot, session_id, requests_served=cfg.repair_requests_enabled),
    )
