"""SAP adoption reconciliation, read-only.

Adoption is decided from what SAP holds NOW -- our nightly copy of MARC (MINBE, MABST, DISMM), matched on MATNR +
WERKS -- against the approved values. No SAP change history (CDHDR/CDPOS) is read, no SAP call is made, and safety
stock is not part of it. The rules and the window live in ``app.initiatives.i7.adoption_tracking`` (``evaluate`` for
one reading, ``tracker`` for the window, best status, refresh check and history); this module serves them.

**The window starts at the SAP handover**: the day the final approval put the recommendation at
``SAP_EXECUTION_PENDING`` (``_handoff_dates``), and runs the policy's monitoring window (7 days). A recommendation not
handed over yet has no window, is Pending, and reads no SAP values.

**Checked every night** (``run_daily_adoption_check``, called by the nightly timer) for recommendations (Stock item,
OAR to Stock item) and for Stock item to OAR conversion requests. Each night writes one history row per item
(``i7_sap_adoption_check``) and updates its summary (``i7_sap_adoption``), which keeps the best status seen in the
window. The page endpoints below read the same assessment but write nothing: the nightly check is the only writer, so
viewing a page can never add history or change a result.
"""

import logging

from dataclasses import dataclass
from decimal import Decimal
from datetime import date, datetime, time, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.i7.deps import get_session, load_latest_recommendation
from app.api.i7.recommendations import ValueChange, _apply_filters, _display_fields_for, _latest_only
from app.initiatives.i7.kpi_formulas.currency import zar_currency_for
from app.initiatives.i7.kpi_formulas.expression import evaluate
from app.initiatives.i7.kpi_formulas.resolved import load_active
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.adoption_tracking import evaluate as ev
from app.initiatives.i7.adoption_tracking import tracker
# The SAP values reader, through the adoption tracking module that owns it: nothing outside I07's initiative code
# imports the staging adapters (tests/i7/test_staging_streaming.py).
from app.initiatives.i7.adoption_tracking.tracker import PlanningValuesReader
from app.initiatives.i7.adoption_tracking import value_change as vc
from app.initiatives.i7.recommendations.types import (
    AdoptionFieldReport,
    AdoptionResult,
    AdoptionStatus,
    ApprovalAction,
    LifecycleStatus,
)
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation, SapAdoptionResult
from app.schemas.i7.adoption import (
    AdoptionFieldRow,
    AdoptionListItem,
    AdoptionListResponse,
    AdoptionResponse,
    AdoptionStatusCount,
    AdoptionSummary,
    AdoptionValues,
    AdoptionValueSet,
)

router = APIRouter(tags=["i7-adoption"])

MAX_PAGE_SIZE = 200
"""Same bound as the recommendations list endpoint -- this is a table, not a
bulk export."""


logger = logging.getLogger(__name__)

HANDED_OFF_STATUSES: tuple[str, ...] = (
    LifecycleStatus.SAP_EXECUTION_PENDING.value,
    LifecycleStatus.SAP_EXECUTED.value,
    LifecycleStatus.ADOPTED.value,
    LifecycleStatus.PARTIALLY_ADOPTED.value,
    LifecycleStatus.NOT_ADOPTED.value,
)
"""Every state a recommendation can be in once its final approval has handed it to SAP."""

NOT_REVIEWED_STATUSES: tuple[str, ...] = (LifecycleStatus.READY_FOR_REVIEW.value, LifecycleStatus.NOT_EVALUABLE.value)
"""Nobody has reviewed it yet -- the Recommendations page's Pending Review group (``STATUS_GROUPS``)."""

KNOWN_STATUSES: tuple[str, ...] = ("ADOPTED", "PARTIALLY_ADOPTED", "NOT_ADOPTED")
"""Adoption results SAP evidence has decided."""

_ID_CHUNK = 500


def _handoff_dates(session: Session, recommendation_ids: list[str]) -> dict[str, date]:
    """The date each recommendation was handed over for SAP implementation, in one query.

    The newest ledger entry where the action was an approval that ended in
    ``SAP_EXECUTION_PENDING`` -- the final step of the chain, which is what hands the
    recommendation to VZI to change in SAP. An earlier role's approval ends in
    ``PENDING_APPROVAL`` and is not it. Nothing before this entry (generation, review,
    waiting in the approval chain) counts towards the monitoring window.

    (This used to look for ``APPROVED``, a state the workflow never produces: final approval
    goes straight to ``SAP_EXECUTION_PENDING``. So no date was ever found and every window
    started at ``generated_at``.)
    """
    if not recommendation_ids:
        return {}
    rows = session.execute(
        select(ApprovalLedgerEntry.recommendation_id, func.max(ApprovalLedgerEntry.timestamp))
        .where(
            ApprovalLedgerEntry.recommendation_id.in_(recommendation_ids),
            ApprovalLedgerEntry.action == ApprovalAction.APPROVE.value,
            ApprovalLedgerEntry.new_status == LifecycleStatus.SAP_EXECUTION_PENDING.value,
        )
        .group_by(ApprovalLedgerEntry.recommendation_id)
    ).all()
    return {rid: stamp.date() for rid, stamp in rows if stamp is not None}


@dataclass(frozen=True)
class _AdoptionView:
    """One recommendation's adoption result with everything the page shows."""

    result: AdoptionResult
    is_conversion: bool
    reports: tuple[AdoptionFieldReport, ...]
    detail: str
    check_type: str
    approved_on: date | None
    window_ends_on: date | None
    window_open: bool
    pending: bool
    already_satisfied: bool = False
    outcome_note: str | None = None
    first_partial_on: date | None = None
    adopted_on: date | None = None
    final: bool = False
    sap_now: ev.SapValues | None = None
    """SAP's current MARC values, as read for this check; ``None`` when SAP was not read."""


def _not_started_detail(row: Recommendation, window_days: int | None) -> str:
    if row.status == LifecycleStatus.REJECTED.value:
        return "Rejected: it will not be handed over to SAP."
    return _awaiting_handover_detail(window_days)


def _awaiting_handover_detail(window_days: int | None) -> str:
    days = f"{window_days}-day " if window_days is not None else ""
    return f"Waiting for final approval and handover to SAP. The {days}SAP check has not started."


def _is_conversion(row: Recommendation) -> bool:
    return bool(row.is_oar and row.conversion_eligibility == "ELIGIBLE")


def _view_from(assessment: "tracker.Assessment", is_conversion: bool) -> _AdoptionView:
    """The page's view of one assessment."""
    observation = assessment.observation
    reports = tuple(
        AdoptionFieldReport(
            key=f.key, label=f.label, expected=f.approved, before=f.baseline, now=f.current,
            changed_on=None, changed_time=None, days_after=None, matched=f.exact,
            toward=f.toward if f.key != "mrp_type" else None, direction=f.direction,
        )
        for f in observation.fields
    )
    result = AdoptionResult(
        status=AdoptionStatus(assessment.status),
        expected=tuple((f.key, f.approved) for f in observation.fields),
        observed=tuple((f.key, f.current or "") for f in observation.fields),
        matched_fields=observation.matched,
        mismatched_fields=observation.mismatched,
        detail=assessment.detail,
    )
    labels = [report.label for report in reports]
    return _AdoptionView(
        result=result,
        is_conversion=is_conversion,
        reports=reports,
        detail=assessment.detail,
        check_type=" · ".join(labels) if labels else ("Min-Max conversion" if is_conversion else "Planning parameters"),
        approved_on=assessment.window_start,
        window_ends_on=assessment.window_end,
        window_open=assessment.window_open,
        pending=assessment.pending,
        already_satisfied=assessment.already_satisfied,
        outcome_note=assessment.note,
        first_partial_on=assessment.first_partial_on,
        adopted_on=assessment.adopted_on,
        final=assessment.final,
        sap_now=assessment.current,
    )


def _build_view(
    session: Session,
    row: Recommendation,
    policy: PolicyDocument,
    handed_off_on: date | None,
    today: date | None = None,
    *,
    reader: PlanningValuesReader | None = None,
    refresh_at: datetime | None = None,
    baseline_mrp_type: str | None = None,
) -> _AdoptionView:
    """One recommendation's adoption, as of ``today``. Reads SAP's current values and the stored summary; writes nothing.

    ``handed_off_on`` is the day the final approval handed it to SAP (``_handoff_dates``). ``None`` means it has not
    been: no window has started, SAP's values are not read, and the row is Pending.
    """
    today = today or datetime.now(timezone.utc).date()
    window_days = policy.adoption.monitoring_window_days
    is_conversion = _is_conversion(row)

    if handed_off_on is None or window_days is None:
        expected = tuple(
            (key, format(value.normalize(), "f"))
            for key, value in (("reorder_point", row.recommended_rop), ("maximum_stock", row.recommended_max_stock))
            if value is not None
        )
        return _AdoptionView(
            result=AdoptionResult(
                status=AdoptionStatus.UNKNOWN, expected=expected, observed=(), matched_fields=(),
                mismatched_fields=(), detail=_not_started_detail(row, window_days),
            ),
            is_conversion=is_conversion,
            reports=(),
            detail=_not_started_detail(row, window_days),
            check_type="Min-Max conversion" if is_conversion else "Planning parameters",
            approved_on=None,
            window_ends_on=None,
            window_open=True,
            pending=True,
        )

    if baseline_mrp_type is None:
        baseline_mrp_type = tracker.staged_mrp_types(session, [(row.sap_material_number, row.sap_plant_code)]).get(
            (row.sap_material_number, row.sap_plant_code)
        )
    subject = tracker.recommendation_subject(row, handed_off_on, baseline_mrp_type)
    assessment = tracker.assess(
        session,
        subject,
        today,
        window_days,
        reader=reader or PlanningValuesReader(session),
        refresh_at=(
            refresh_at if refresh_at is not None
            else tracker.latest_marc_refresh(session, at=datetime.combine(today, time.max, tzinfo=timezone.utc))
        ),
        summary=tracker.summary_for(session, subject.key, subject.handed_off_on),
    )
    return _view_from(assessment, is_conversion)


def _value_set(values: vc.Values) -> AdoptionValueSet:
    return AdoptionValueSet(
        rop=values.rop,
        max_stock=values.max_stock,
        rop_value_change=values.rop_value_change,
        max_stock_value_change=values.max_stock_value_change,
    )


def _values_for(
    row: Recommendation,
    view: _AdoptionView,
    system: tuple[Decimal | None, Decimal | None],
    price_currency: str | None,
) -> AdoptionValues:
    """The recommended and SAP-adopted values of one row, each with its Value change against SAP at generation."""
    price = row.unit_price
    before = (row.current_rop, row.current_max_stock)
    approved = (row.recommended_rop, row.recommended_max_stock)
    sap_now = view.sap_now
    return AdoptionValues(
        unit_price=price,
        currency=zar_currency_for(price_currency) if price is not None else None,
        before=AdoptionValueSet(rop=before[0], max_stock=before[1]),
        system_recommended=_value_set(vc.priced(price, before, *system)),
        approved=_value_set(vc.priced(price, before, *approved)),
        adjusted=system != approved,
        sap_now=None if sap_now is None else _value_set(vc.priced(price, before, sap_now.rop, sap_now.max_stock)),
    )


def _field_rows(reports: tuple[AdoptionFieldReport, ...]) -> list[AdoptionFieldRow]:
    return [AdoptionFieldRow(**report._asdict()) for report in reports]


@dataclass(frozen=True)
class AdoptionRunSummary:
    """What one daily check did, for the nightly log."""

    checked: int = 0
    adopted: int = 0
    partially_adopted: int = 0
    not_adopted: int = 0
    pending: int = 0
    """Checked, and still waiting: SAP does not hold the approved values yet, or no MARC refresh after the window yet."""
    skipped: int = 0
    """Left alone: already checked today, already final, or no handover date on record."""
    failed: int = 0

    def __str__(self) -> str:
        return (
            f"{self.checked} checked ({self.adopted} adopted, {self.partially_adopted} partially adopted, "
            f"{self.not_adopted} not adopted, {self.pending} pending), {self.skipped} skipped, {self.failed} failed"
        )


def _handed_off_recommendations(session: Session) -> list[Recommendation]:
    """The newest recommendation per material-plant that has something to adopt and has been handed to SAP."""
    statement = _latest_only(
        _apply_filters(
            select(Recommendation),
            status=None,
            plant=None,
            material=None,
            demand_class=None,
            is_oar=None,
            confidence=None,
            criticality=None,
            generated_from=None,
            generated_to=None,
            actionable=True,
        )
    ).where(Recommendation.status.in_(HANDED_OFF_STATUSES))
    return session.execute(statement).scalars().all()


def run_daily_adoption_check(
    session_factory, today: date | None = None
) -> AdoptionRunSummary:
    """Compare SAP's current values with the approved ones for everything handed over to SAP, once a day.

    Run by the nightly timer. Covers recommendations (Stock item, OAR to Stock item) and Stock item to OAR conversion
    requests. Read-only towards SAP; the only writes are one ``i7_sap_adoption_check`` row per item and day and its
    ``i7_sap_adoption`` summary.

    * Only items a final approval has handed over have a window, so only they are looked at.
    * A final result (adopted, already satisfied, or decided after the window) is not checked again.
    * Repeating the run on the same day writes nothing: the history is unique per item and day.
    * One item failing is logged and counted, and does not stop the rest.
    """
    today = today or datetime.now(timezone.utc).date()
    policy = PolicyDocument()
    window_days = policy.adoption.monitoring_window_days
    # The time of day is now; the date is the run's own (the same thing outside tests).
    now = datetime.combine(today, datetime.now(timezone.utc).timetz())
    counts = {"checked": 0, "adopted": 0, "partially_adopted": 0, "not_adopted": 0, "pending": 0, "skipped": 0, "failed": 0}
    if window_days is None:
        return AdoptionRunSummary(**counts)

    with session_factory() as session:
        reader = PlanningValuesReader(session)
        refresh_at = tracker.latest_marc_refresh(session, at=now)

        subjects: list[tracker.Subject] = []
        rows = _handed_off_recommendations(session)
        handed_off: dict[str, date] = {}
        ids = [row.recommendation_id for row in rows]
        for start in range(0, len(ids), _ID_CHUNK):
            handed_off.update(_handoff_dates(session, ids[start : start + _ID_CHUNK]))
        mrp_types = tracker.staged_mrp_types(session, [(row.sap_material_number, row.sap_plant_code) for row in rows])
        for row in rows:
            handed_off_on = handed_off.get(row.recommendation_id)
            if handed_off_on is None:
                logger.warning(
                    "adoption check: %s is at %s but no final approval is on the ledger; no window to check",
                    row.recommendation_id, row.status,
                )
                counts["skipped"] += 1
                continue
            subjects.append(
                tracker.recommendation_subject(
                    row, handed_off_on, mrp_types.get((row.sap_material_number, row.sap_plant_code))
                )
            )
        subjects.extend(tracker.reverse_subjects(session))

        for subject in subjects:
            try:
                summary = tracker.summary_for(session, subject.key, subject.handed_off_on)
                if summary is not None and summary.subject_type is not None and summary.finalised_on is not None:
                    counts["skipped"] += 1
                    continue
                if tracker.checked_on(session, subject.key, today):
                    counts["skipped"] += 1
                    continue
                assessment = tracker.assess(
                    session, subject, today, window_days, reader=reader, refresh_at=refresh_at, summary=summary,
                )
                tracker.record(session, assessment, today, now)
            except Exception:  # noqa: BLE001 -- one item must not stop the others
                session.rollback()
                logger.exception("adoption check failed for %s", subject.key)
                counts["failed"] += 1
                continue
            counts["checked"] += 1
            status = assessment.status
            if status == ev.ADOPTED:
                counts["adopted"] += 1
            elif status == ev.PARTIALLY_ADOPTED:
                counts["partially_adopted"] += 1
            elif status == ev.NOT_ADOPTED:
                counts["not_adopted"] += 1
            else:
                counts["pending"] += 1

    summary = AdoptionRunSummary(**counts)
    logger.info("adoption check for %s: %s", today.isoformat(), summary)
    return summary


@router.get(
    "/recommendations/{recommendation_id}/adoption",
    response_model=AdoptionResponse,
    summary="Get SAP adoption reconciliation status",
    description="ADOPTED / PARTIALLY_ADOPTED / NOT_ADOPTED / UNKNOWN: the approved reorder point and max stock "
    "(and, for an OAR to Stock item conversion, a Min-Max MRP type) compared with what SAP holds now, from the "
    "nightly copy of MARC, within the monitoring window that starts when the final approval hands the "
    "recommendation to SAP. The best status seen in the window is kept. UNKNOWN means still pending (window open, "
    "or no MARC refresh after it yet) or no MARC row -- never NOT_ADOPTED. already_satisfied says SAP already held "
    "the approved values when the recommendation was made. Read-only: no SAP call, and nothing is written (the "
    "nightly check records results).",
    responses={404: {"description": "Recommendation not found"}},
)
def get_adoption(
    recommendation_id: str, session: Annotated[Session, Depends(get_session)]
) -> AdoptionResponse:
    row: Recommendation = load_latest_recommendation(session, recommendation_id)
    policy = PolicyDocument()
    view = _build_view(
        session, row, policy, _handoff_dates(session, [recommendation_id]).get(recommendation_id)
    )
    result, is_conversion_adoption = view.result, view.is_conversion
    detail = view.detail
    currency = _display_fields_for(session, {row.sap_material_number}).get(row.sap_material_number, (None, None))[1]
    values = _values_for(row, view, vc.system_recommended(session, [row])[row.id], currency)

    return AdoptionResponse(
        recommendation_id=recommendation_id,
        status=result.status.value,
        expected=dict(result.expected),
        observed=dict(result.observed),
        matched_fields=list(result.matched_fields),
        mismatched_fields=list(result.mismatched_fields),
        detail=detail,
        check_type=view.check_type,
        fields=_field_rows(view.reports),
        approved_on=view.approved_on,
        window_ends_on=view.window_ends_on,
        window_open=view.window_open,
        pending=view.pending,
        is_conversion_adoption=is_conversion_adoption,
        already_satisfied=view.already_satisfied,
        outcome_note=view.outcome_note,
        first_partial_on=view.first_partial_on,
        adopted_on=view.adopted_on,
        values=values,
    )


@router.get(
    "/recommendations/adoption",
    response_model=AdoptionListResponse,
    summary="Portfolio-wide SAP adoption reconciliation",
    description="The same read-only ADOPTED / PARTIALLY_ADOPTED / NOT_ADOPTED "
    "/ UNKNOWN reconciliation as the per-recommendation endpoint, computed for "
    "a filtered, paginated page of recommendations -- for a dedicated "
    "adoption-tracking table rather than one recommendation at a time. Only "
    "material-plants with an actual calculated recommendation (a non-null "
    "recommended reorder point or max stock) are listed -- "
    "there is nothing to reconcile adoption of for the far larger set that "
    "never reached a calculated value (see docs on the upstream data gaps). "
    "Supports the same filters as GET /recommendations. Registered before "
    "/{recommendation_id} so 'adoption' is never read as one.",
)
def list_adoption(
    session: Annotated[Session, Depends(get_session)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    status: str | None = None,
    plant: str | None = None,
    material: str | None = None,
    demand_class: str | None = None,
    is_oar: bool | None = None,
    confidence: str | None = None,
    criticality: str | None = None,
    recommendation_type: Annotated[
        Literal["oar", "stock_to_oar", "stock_item"] | None,
        Query(
            alias="type",
            description="The page's toggle. oar: OAR to Stock item (OAR materials converting to Min-Max). "
            "stock_to_oar: Stock item to OAR (approved conversion requests handed to SAP). stock_item: reorder point / "
            "max stock changes. Omit for OAR to Stock item and Stock item together.",
        ),
    ] = None,
) -> AdoptionListResponse:
    if recommendation_type == "stock_to_oar":
        return _list_stock_to_oar(session, page=page, page_size=page_size, plant=plant, material=material)

    # Adoption tracking is a per-material-plant view, not a per-run history --
    # see _latest_only's docstring for why a material-plant can have more
    # than one Recommendation row and why only the newest is eligible here.
    base = _latest_only(
        _apply_filters(
            select(Recommendation),
            status=status,
            plant=plant,
            material=material,
            demand_class=demand_class,
            is_oar=is_oar,
            confidence=confidence,
            criticality=criticality,
            generated_from=None,
            generated_to=None,
            # Only material-plants with something to adopt: an OAR one eligible for the Min-Max
            # conversion, or a stock item with a changed reorder point or maximum stock (a
            # safety-stock-only change is not tracked). The vast majority of the catalogue never reaches a calculated value (see the
            # upstream criticality/history/lead-time data gaps), and a not-eligible OAR or an
            # unchanged stock item has nothing for an adoption check to reconcile against.
            actionable=True,
        )
    )
    # The toggle, on the OAR flag alone: an actionable OAR row is one converting to Min-Max (OAR to Stock item), every
    # other actionable row is a stock item's change. Not the Recommendations page's "stock_item" type, which also
    # hides stock items flagged for OAR -- an approved change to one of those is still tracked here.
    if recommendation_type == "oar":
        base = base.where(Recommendation.is_oar)
    elif recommendation_type == "stock_item":
        base = base.where(or_(~Recommendation.is_oar, Recommendation.is_oar.is_(None)))

    total = session.execute(select(func.count()).select_from(base.subquery())).scalar_one()

    statement = (
        base.order_by(Recommendation.generated_at.desc(), Recommendation.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = session.execute(statement).scalars().all()
    return AdoptionListResponse(items=adoption_items(session, rows), total=total, page=page, page_size=page_size)


def adoption_items(session: Session, rows: list[Recommendation]) -> list[AdoptionListItem]:
    """The Adoption Tracking list's rows for these recommendations (Stock item, OAR to Stock item), in their order:
    today's check of SAP's values against the approved ones, with both sets' Value change. Writes nothing."""
    policy = PolicyDocument()
    handed_off = _handoff_dates(session, [row.recommendation_id for row in rows])
    reader = PlanningValuesReader(session)
    refresh_at = tracker.latest_marc_refresh(session)
    mrp_types = tracker.staged_mrp_types(session, [(row.sap_material_number, row.sap_plant_code) for row in rows])
    display = _display_fields_for(session, {row.sap_material_number for row in rows})
    system = vc.system_recommended(session, rows)
    items = []
    for row in rows:
        description, currency = display.get(row.sap_material_number, (None, None))
        view = _build_view(
            session, row, policy, handed_off.get(row.recommendation_id), reader=reader, refresh_at=refresh_at,
            baseline_mrp_type=mrp_types.get((row.sap_material_number, row.sap_plant_code)),
        )
        items.append(
            AdoptionListItem(
                recommendation_id=row.recommendation_id,
                sap_material_number=row.sap_material_number,
                sap_plant_code=row.sap_plant_code,
                description=description,
                recommendation_type=ev.OAR_TO_STOCK if view.is_conversion else ev.STOCK_ITEM,
                status=view.result.status.value,
                is_conversion_adoption=view.is_conversion,
                detail=view.detail,
                check_type=view.check_type,
                fields=_field_rows(view.reports),
                approved_on=view.approved_on,
                window_ends_on=view.window_ends_on,
                window_open=view.window_open,
                pending=view.pending,
                already_satisfied=view.already_satisfied,
                outcome_note=view.outcome_note,
                first_partial_on=view.first_partial_on,
                adopted_on=view.adopted_on,
                values=_values_for(row, view, system[row.id], currency),
            )
        )
    return items


#: A Convert to OAR request still in the approval chain: listed as not started, the way the other two toggles list a
#: recommendation not yet handed to SAP.
REQUEST_IN_APPROVAL: tuple[str, ...] = (
    LifecycleStatus.PENDING_APPROVAL.value,
    LifecycleStatus.SENT_BACK.value,
    LifecycleStatus.HELD.value,
)

#: What a Convert to OAR material with no request yet is waiting for.
NOT_RAISED_DETAIL = "Not reviewed yet: no one has raised Convert to OAR for it, so nothing has been handed to SAP."


def _handed_request_ids(session: Session) -> set[int]:
    """Every Stock item to OAR request a final approval handed to SAP, whatever its status now -- the same handover
    ``tracker.reverse_subjects(include_past=True)`` dates, without building each request's baseline."""
    from app.models.i7_reverse import ReverseApprovalLedger

    return set(
        session.execute(
            select(ReverseApprovalLedger.request_id)
            .where(
                ReverseApprovalLedger.action == "APPROVE",
                ReverseApprovalLedger.new_status == LifecycleStatus.SAP_EXECUTION_PENDING.value,
            )
            .distinct()
        ).scalars()
    )


def _stock_to_oar_population(
    session: Session, *, plant: str | None, material: str | None, handed_ids: set[int], run=None, candidates=None
) -> tuple[set[tuple[str, str]], dict]:
    """The Stock item to OAR material-plants, ``(keys, newest request per key)``: every one the newest Min-Max -> OAR run
    puts in Convert to OAR, and every one whose newest request a final approval handed to SAP. One definition for the
    Adoption Tracking tab and for every SAP adoption count.

    ``run``: one given run (a quarterly report's) instead of the newest -- its Convert to OAR materials and only the
    requests raised from it. ``candidates``: the run's Convert to OAR material-plants as a final report saved them, for a
    run whose own rows have since been pruned."""
    from app.initiatives.i7.reverse_conversion.snapshot import latest_run
    from app.initiatives.i7.reverse_conversion.types import ReverseCategory
    from app.models.i7_reverse import ReverseConversionRequest, ReverseRecommendation

    def wanted(material_number: str, plant_code: str) -> bool:
        return (plant is None or plant_code == plant) and (material is None or material in material_number)

    one_run = run is not None
    run = run if one_run else latest_run(session)
    if candidates is not None:
        candidates = {key for key in candidates if wanted(*key)}
    elif run is None:
        candidates = set()
    else:
        candidates = {
            (m, p)
            for m, p in session.execute(
                select(ReverseRecommendation.sap_material_number, ReverseRecommendation.sap_plant_code).where(
                    ReverseRecommendation.run_id == run.id, ReverseRecommendation.category == ReverseCategory.RECOMMENDED_FOR_OAR.value
                )
            )
            if wanted(m, p)
        }
    requests = select(ReverseConversionRequest)
    if one_run:
        requests = requests.where(ReverseConversionRequest.run_id == run.id)
    newest: dict[tuple[str, str], ReverseConversionRequest] = {}
    for request in session.execute(requests).scalars():
        key = (request.sap_material_number, request.sap_plant_code)
        if wanted(*key) and (key not in newest or request.id > newest[key].id):
            newest[key] = request
    # A material-plant is listed when the run recommends it, or its newest request reached SAP.
    keys = candidates | {key for key, request in newest.items() if request.id in handed_ids}
    return keys, newest


def stock_to_oar_counts(session: Session, *, plant: str | None = None) -> "AdoptionCounts":
    """The SAP adoption counts over the Stock item to OAR material-plants -- the same set, and the same state per row, as
    the Adoption Tracking page's Stock item to OAR tab:

    * newest request handed to SAP -> its result in ``i7_sap_adoption`` (``REV-<request id>``, the newest row), or
      Pending while there is none;
    * no request raised -> Not reviewed;
    * a request still in the approval chain, or rejected -> in no card (as a recommendation in the chain is not).
    """
    handed = _handed_request_ids(session)
    keys, newest = _stock_to_oar_population(session, plant=plant, material=None, handed_ids=handed)
    not_reviewed = 0
    handed_keys: list[str] = []
    for key in keys:
        request = newest.get(key)
        if request is None:
            not_reviewed += 1
        elif request.id in handed:
            handed_keys.append(f"{tracker.REVERSE_KEY_PREFIX}{request.id}")
    latest: dict[str, tuple[int, str]] = {}
    for start in range(0, len(handed_keys), _ID_CHUNK):
        for row_id, key, status in session.execute(
            select(SapAdoptionResult.id, SapAdoptionResult.recommendation_id, SapAdoptionResult.status).where(
                SapAdoptionResult.recommendation_id.in_(handed_keys[start : start + _ID_CHUNK])
            )
        ):
            if key not in latest or row_id > latest[key][0]:
                latest[key] = (row_id, status)
    statuses = [status for _, status in latest.values()]
    adopted = statuses.count("ADOPTED")
    partially = statuses.count("PARTIALLY_ADOPTED")
    not_adopted = statuses.count("NOT_ADOPTED")
    return AdoptionCounts(
        tracked=len(keys),
        adopted=adopted,
        partially_adopted=partially,
        not_adopted=not_adopted,
        pending=len(handed_keys) - (adopted + partially + not_adopted),
        not_reviewed=not_reviewed,
    )


def _list_stock_to_oar(
    session: Session, *, page: int, page_size: int, plant: str | None, material: str | None
) -> AdoptionListResponse:
    """The Stock item to OAR view, one row per material-plant, as the other two toggles list every recommendation:

    * every material-plant the newest Min-Max -> OAR run puts in Convert to OAR (category Recommended for OAR), and
    * every one whose conversion request a final approval handed to SAP, whatever run it came from.

    Each row's state is its newest request's: handed to SAP -> today's check of SAP's MRP type (the assessment the
    nightly check records); in the approval chain -> not started; rejected -> not started, and never will be; no
    request -> not reviewed. Rows with a request come first, newest first (handover day, else the request's last
    change); then the rest by material. No Value change: a conversion to OAR has no reorder point / max stock to value.
    """
    items, total = stock_to_oar_adoption_items(session, plant=plant, material=material, page=page, page_size=page_size)
    return AdoptionListResponse(items=items, total=total, page=page, page_size=page_size)


def stock_to_oar_adoption_items(
    session: Session,
    *,
    plant: str | None = None,
    material: str | None = None,
    run=None,
    candidates=None,
    page: int | None = None,
    page_size: int | None = None,
) -> tuple[list[AdoptionListItem], int]:
    """The Stock item to OAR tab's rows, ``(items, total)``: one page of them, or every one with no ``page``. ``run``
    narrows them to one Min-Max -> OAR run (see :func:`_stock_to_oar_population`)."""
    handed = {subject.request_id: subject for subject in tracker.reverse_subjects(session, include_past=True)}
    keys, newest = _stock_to_oar_population(session, plant=plant, material=material, handed_ids=set(handed), run=run, candidates=candidates)
    with_request: list[tuple[date, str, tuple[str, str]]] = []
    without: list[tuple[str, str]] = []
    for key in keys:
        request = newest.get(key)
        if request is None:
            without.append(key)
            continue
        subject = handed.get(request.id)
        day = subject.handed_off_on if subject is not None else (request.updated_at or request.submitted_at).date()
        with_request.append((day, f"{tracker.REVERSE_KEY_PREFIX}{request.id}", key))
    with_request.sort(reverse=True)
    ordered = [key for _, _, key in with_request] + sorted(without)
    window = ordered if page is None or page_size is None else ordered[(page - 1) * page_size : page * page_size]

    policy = PolicyDocument()
    window_days = policy.adoption.monitoring_window_days
    today = datetime.now(timezone.utc).date()
    reader = PlanningValuesReader(session)
    refresh_at = tracker.latest_marc_refresh(session)
    display = _display_fields_for(session, {m for m, _ in window})
    items = []
    for key in window:
        material_number, plant_code = key
        description, _ = display.get(material_number, (None, None))
        request = newest.get(key)
        subject = handed.get(request.id) if request is not None else None
        if subject is None or window_days is None:
            # Not handed to SAP: SAP is not read and no window has started.
            if request is None:
                detail = NOT_RAISED_DETAIL
            elif request.status == LifecycleStatus.REJECTED.value:
                detail = "Rejected: it will not be handed over to SAP."
            else:
                detail = _awaiting_handover_detail(window_days)
            items.append(
                AdoptionListItem(
                    recommendation_id=(
                        f"{tracker.REVERSE_KEY_PREFIX}{request.id}" if request is not None
                        else f"{tracker.REVERSE_KEY_PREFIX}{material_number}-{plant_code}"
                    ),
                    sap_material_number=material_number,
                    sap_plant_code=plant_code,
                    description=description,
                    recommendation_type=ev.STOCK_TO_OAR,
                    status=AdoptionStatus.UNKNOWN.value,
                    is_conversion_adoption=True,
                    detail=detail,
                    check_type="MRP type",
                    window_open=True,
                    pending=True,
                    values=None,
                )
            )
            continue
        assessment = tracker.assess(
            session, subject, today, window_days, reader=reader, refresh_at=refresh_at,
            summary=tracker.summary_for(session, subject.key, subject.handed_off_on),
        )
        view = _view_from(assessment, is_conversion=True)
        items.append(
            AdoptionListItem(
                recommendation_id=subject.key,
                sap_material_number=subject.material,
                sap_plant_code=subject.plant,
                description=description,
                recommendation_type=ev.STOCK_TO_OAR,
                status=view.result.status.value,
                is_conversion_adoption=True,
                detail=view.detail,
                check_type=view.check_type,
                fields=_field_rows(view.reports),
                approved_on=view.approved_on,
                window_ends_on=view.window_ends_on,
                window_open=view.window_open,
                pending=view.pending,
                already_satisfied=view.already_satisfied,
                outcome_note=view.outcome_note,
                first_partial_on=view.first_partial_on,
                adopted_on=view.adopted_on,
                values=None,
            )
        )
    return items, len(ordered)


@dataclass(frozen=True)
class AdoptionCounts:
    """The adoption ledger's counts over the recommendations that have something to adopt."""

    tracked: int
    adopted: int
    partially_adopted: int
    not_adopted: int
    pending: int = 0
    """Approved by every role and handed to SAP (``SAP_EXECUTION_PENDING`` or later), with no adoption result yet:
    waiting on the SAP side. A recommendation still in review or in the approval chain is NOT pending here."""
    not_reviewed: int = 0
    """Nobody has reviewed it yet: the statuses the Recommendations page shows as Pending Review
    (``READY_FOR_REVIEW``, ``NOT_EVALUABLE``)."""

    @property
    def known(self) -> int:
        return self.adopted + self.partially_adopted + self.not_adopted

    def __add__(self, other: "AdoptionCounts") -> "AdoptionCounts":
        return AdoptionCounts(
            tracked=self.tracked + other.tracked,
            adopted=self.adopted + other.adopted,
            partially_adopted=self.partially_adopted + other.partially_adopted,
            not_adopted=self.not_adopted + other.not_adopted,
            pending=self.pending + other.pending,
            not_reviewed=self.not_reviewed + other.not_reviewed,
        )


def adoption_counts(
    session: Session,
    *,
    plant: str | None = None,
    demand_type: str | None = None,
    demand_class: str | None = None,
    criticality_level: str | None = None,
    value_change: ValueChange | None = None,
) -> AdoptionCounts:
    """The SAP adoption counts every adoption card, chart and rate reads.

    Which items, by the Overview's filters:

    * ``type`` omitted (Recommendation filter All) -> recommendations (Stock item, OAR to Stock item) **plus** the Stock
      item to OAR conversion requests (``stock_to_oar_counts``);
    * ``type=oar`` / ``type=stock_item`` -> recommendations of that kind only;
    * ``type=stock_to_oar``, or Value Change ``released_oar_only`` (Stock Item to OAR) -> the conversion requests only.
      Their adoption is the request's (SAP's MRP type turned OAR), not the stock item's reorder point change, which is
      never handed to SAP for a material eligible to convert.

    A conversion request has no demand class, criticality level or reorder point value change, so with any of those
    filters set (other than ``released_oar_only``) only recommendations are counted."""
    if demand_type == "stock_to_oar" or value_change == "released_oar_only":
        return stock_to_oar_counts(session, plant=plant)
    counts = _recommendation_counts(
        session, plant=plant, demand_type=demand_type, demand_class=demand_class,
        criticality_level=criticality_level, value_change=value_change,
    )
    if demand_type is None and demand_class is None and criticality_level is None and value_change is None:
        counts = counts + stock_to_oar_counts(session, plant=plant)
    return counts


def _recommendation_counts(
    session: Session,
    *,
    plant: str | None,
    demand_type: str | None,
    demand_class: str | None,
    criticality_level: str | None,
    value_change: ValueChange | None,
) -> AdoptionCounts:
    def tracked(*columns):
        """The newest recommendation per material-plant that has something to adopt -- the same
        set GET /recommendations?actionable=true lists."""
        return _latest_only(
            _apply_filters(
                select(*columns),
                status=None,
                plant=plant,
                material=None,
                demand_class=demand_class,
                is_oar=None,
                confidence=None,
                criticality=None,
                generated_from=None,
                generated_to=None,
                demand_type=demand_type,
                criticality_level=criticality_level,
                value_change=value_change,
                actionable=True,
            )
        )

    total_tracked = session.execute(
        select(func.count()).select_from(tracked(Recommendation.id).subquery())
    ).scalar_one()
    by_status = dict(
        session.execute(
            select(SapAdoptionResult.status, func.count())
            .where(SapAdoptionResult.recommendation_id.in_(tracked(Recommendation.recommendation_id)))
            .group_by(SapAdoptionResult.status)
        ).all()
    )
    known_ids = select(SapAdoptionResult.recommendation_id).where(SapAdoptionResult.status.in_(KNOWN_STATUSES))
    waiting_for_sap = session.execute(
        select(func.count()).select_from(
            tracked(Recommendation.id)
            .where(
                Recommendation.status.in_(HANDED_OFF_STATUSES),
                Recommendation.recommendation_id.not_in(known_ids),
            )
            .subquery()
        )
    ).scalar_one()
    not_reviewed = session.execute(
        select(func.count()).select_from(
            tracked(Recommendation.id).where(Recommendation.status.in_(NOT_REVIEWED_STATUSES)).subquery()
        )
    ).scalar_one()
    return AdoptionCounts(
        tracked=total_tracked,
        adopted=by_status.get("ADOPTED", 0),
        partially_adopted=by_status.get("PARTIALLY_ADOPTED", 0),
        not_adopted=by_status.get("NOT_ADOPTED", 0),
        pending=waiting_for_sap,
        not_reviewed=not_reviewed,
    )


@router.get(
    "/recommendations/adoption/summary",
    response_model=AdoptionSummary,
    summary="Portfolio-wide SAP adoption counts, over every recommendation with values",
    description="Counts every material-plant with a recommended value (the newest "
    "recommendation for each, optionally for one plant) -- the same set the "
    "Adoption Tracking list shows -- and, with no type (or type=stock_to_oar, or "
    "value_change=released_oar_only), the Stock item to OAR conversion requests "
    "the list's Stock item to OAR tab shows. ADOPTED / PARTIALLY_ADOPTED / NOT_ADOPTED come "
    "from the reconciliation ledger (i7_sap_adoption); everything still waiting "
    "for SAP is counted as unknown_count, shown to people as Pending. "
    "ADOPTED / PARTIALLY_ADOPTED / NOT_ADOPTED are the results already in the "
    "ledger; this endpoint reads no SAP values itself, so it stays fast. "
    "Feeds the Inventory Planning overview's adoption card and the quarterly "
    "report's SAP Adoption section.",
)
def get_adoption_summary(
    session: Annotated[Session, Depends(get_session)],
    plant: Annotated[str | None, Query(description="One SAP plant code; omit for every plant.")] = None,
    demand_type: Annotated[
        Literal["oar", "stock_item", "stock_to_oar"] | None,
        Query(
            alias="type",
            description="oar (OAR to Stock item), stock_item (everything that is not OAR), or stock_to_oar (the Stock "
            "item to OAR conversion requests); omit for all three.",
        ),
    ] = None,
    demand_class: Annotated[str | None, Query(description="The stored demand class.")] = None,
    criticality_level: Annotated[
        Literal["Critical", "High", "Medium", "Low", "Dormant", "Capital"] | None,
        Query(description="The display level: CRITICAL / IMPACT / INSURANCE; Low is NORMAL, OBSOLETE or no tier."),
    ] = None,
    value_change: Annotated[
        ValueChange | None,
        Query(
            description="released / tied_up: count only recommendations whose Value change releases working capital "
            "(ROP goes down) or ties more up (ROP goes up). released_oar_only (Stock Item to OAR): count the Stock "
            "item to OAR conversion requests instead."
        ),
    ] = None,
) -> AdoptionSummary:
    counts = adoption_counts(
        session,
        plant=plant,
        demand_type=demand_type,
        demand_class=demand_class,
        criticality_level=criticality_level,
        value_change=value_change,
    )
    adopted, partially_adopted, not_adopted = counts.adopted, counts.partially_adopted, counts.not_adopted
    pending = counts.pending

    # The rate and the card's count are the formulas in force (the built-in ones unless somebody edited them
    # on the Calculation page). A formula that cannot be worked out -- by default, a rate with nothing known
    # to divide by -- gives None, never a fabricated 0%: an all-pending portfolio must read "not yet measured".
    formulas = load_active(session)
    figures = {
        "adopted": Decimal(adopted),
        "partially_adopted": Decimal(partially_adopted),
        "not_adopted": Decimal(not_adopted),
        "pending": Decimal(pending),
        "not_reviewed": Decimal(counts.not_reviewed),
        "tracked": Decimal(counts.tracked),
    }
    rate = evaluate(formulas.parsed["adoption_rate"], figures)
    adoption_rate = round(float(rate * 100), 1) if isinstance(rate, Decimal) else None
    card = evaluate(formulas.parsed["adopted_card"], figures)
    counted_as_adopted = int(round(card)) if isinstance(card, Decimal) else None

    return AdoptionSummary(
        total_evaluated=counts.tracked,
        by_status=[
            AdoptionStatusCount(status="ADOPTED", count=adopted),
            AdoptionStatusCount(status="PARTIALLY_ADOPTED", count=partially_adopted),
            AdoptionStatusCount(status="NOT_ADOPTED", count=not_adopted),
            AdoptionStatusCount(status="UNKNOWN", count=pending),
        ],
        adopted_count=adopted,
        partially_adopted_count=partially_adopted,
        not_adopted_count=not_adopted,
        unknown_count=pending,
        not_reviewed_count=counts.not_reviewed,
        adoption_rate_percentage=adoption_rate,
        counted_as_adopted=counted_as_adopted,
    )
