"""SAP adoption tracking: the window, the best status, the refresh check and the daily history.

One tracked item is a ``Subject``: an approved recommendation (Stock item, or OAR to Stock item) or an approved Stock
item to OAR conversion request. Its window starts on the handover day (final approval to ``SAP_EXECUTION_PENDING``)
and lasts the policy's monitoring window (7 days). Each night ``assess`` reads SAP's current MARC values, ``evaluate``
decides that reading, and ``record`` writes the day's history row and the summary.

Rules:

* **Best status kept.** The summary keeps the best status seen in the window (ADOPTED > PARTIALLY_ADOPTED >
  NOT_ADOPTED). A later reversal is written to the history but never downgrades it.
* **Only readings of SAP as it was in the window count.** A reading counts towards the window when the MARC refresh it
  came from completed on or before the window's last day (or, with no refresh on record, when it was taken no later
  than the day after it).
* **ADOPTED is final at once**, and nothing is checked again. So is an already-satisfied item (SAP already held the
  approved values when the recommendation was made).
* **Nothing else is final until the window is over AND a MARC refresh completed after its last day is on record**
  (``odata_refresh_completion``). Until then a partial adoption shows as PARTIALLY_ADOPTED and anything else as
  pending (UNKNOWN, note ``AWAITING_REFRESH``); stale or missing SAP data is never called Not adopted. Then the best
  status in the window is final: PARTIALLY_ADOPTED, or NOT_ADOPTED.
* **No MARC row** for the material-plant stays UNKNOWN (note ``NO_MARC_ROW``) and is checked again every day.
* **Idempotent.** The history is unique per item and day: a second run on the same day writes nothing.

No SAP change history (CDHDR/CDPOS) is read, so no exact SAP change time is ever claimed: the dates recorded are the
days a check first DETECTED partial or full adoption.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.initiatives.i7.adapters.planning_values import PlanningValuesReader
from app.initiatives.i7.adoption_tracking import evaluate as ev
from app.models.i7_recommendation import Recommendation, SapAdoptionCheck, SapAdoptionResult
from app.models.ingestion import ODataRefreshCompletion

MARC_REFRESH_SET = "MaterialPlantSet"
"""The OData set that carries MARC's MINBE, MABST and DISMM, read whole by the nightly refresh."""

ALREADY_SATISFIED = "ALREADY_SATISFIED"
NO_MARC_ROW = "NO_MARC_ROW"
AWAITING_REFRESH = "AWAITING_REFRESH"

REVERSE_KEY_PREFIX = "REV-"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _day(value: date) -> str:
    return f"{value.day:02d} {_MONTHS[value.month - 1]} {value.year}"


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    if text.endswith("-"):  # SAP's trailing minus
        text = "-" + text[:-1]
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


# --- what is tracked -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Subject:
    """One approved item to track, with its baseline (SAP at generation) and its approved targets."""

    key: str
    """``i7_sap_adoption.recommendation_id``: the recommendation id, or ``REV-<request id>``."""
    subject_type: str
    material: str
    plant: str
    handed_off_on: date
    approved: ev.SapValues
    baseline: ev.SapValues
    targets: frozenset[str] | None = None
    """The MRP types that count: Min-Max for OAR to Stock item, OAR for Stock item to OAR; ``None`` for a stock item."""
    request_id: int | None = None


def min_max_types() -> frozenset[str]:
    """The configured Min-Max MRP types (``ReverseConversionPolicy.mrp_types``: VB, VM)."""
    from app.initiatives.i7.policy.reverse_conversion import current_reverse_conversion_policy

    return frozenset(code.strip().upper() for code in current_reverse_conversion_policy().mrp_types)


def oar_types() -> frozenset[str]:
    """The configured OAR MRP types (``I7_OAR_MRP_TYPES``: ND, PD)."""
    from app.core.config import get_settings

    return get_settings().i7_oar_mrp_type_set


def staged_mrp_types(session: Session, keys: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str | None]:
    """The MRP type staging holds for each material-plant: SAP's as of the run that generated the recommendations
    (staging only changes when the quarterly pipeline runs)."""
    from app.models.i7_staging import StagedMaterialPlant

    keys = list(keys)
    found: dict[tuple[str, str], str | None] = {}
    materials = sorted({material for material, _ in keys})
    for start in range(0, len(materials), 500):
        for material, plant, mrp in session.execute(
            select(StagedMaterialPlant.sap_material_number, StagedMaterialPlant.sap_plant_code, StagedMaterialPlant.mrp_type)
            .where(StagedMaterialPlant.sap_material_number.in_(materials[start : start + 500]))
        ):
            found[(material, plant)] = mrp
    return {key: found.get(key) for key in keys}


def recommendation_subject(row: Recommendation, handed_off_on: date, baseline_mrp_type: str | None) -> Subject:
    """A handed-over recommendation: OAR to Stock item when it is an OAR material eligible for the Min-Max conversion,
    otherwise a stock item. The approved values are the row's recommended ones (an approver's adjustment is written
    onto the row). Safety stock is never part of it."""
    conversion = bool(row.is_oar and row.conversion_eligibility == "ELIGIBLE")
    return Subject(
        key=row.recommendation_id,
        subject_type=ev.OAR_TO_STOCK if conversion else ev.STOCK_ITEM,
        material=row.sap_material_number,
        plant=row.sap_plant_code,
        handed_off_on=handed_off_on,
        approved=ev.SapValues(row.recommended_rop, row.recommended_max_stock),
        baseline=ev.SapValues(row.current_rop, row.current_max_stock, baseline_mrp_type),
        targets=min_max_types() if conversion else None,
    )


def reverse_subjects(session: Session, *, include_past: bool = False) -> list[Subject]:
    """Every Stock item to OAR request a final approval has handed to SAP, with its baseline from the Min-Max to OAR
    run it was raised from. By default only those still waiting on SAP (what the nightly check tracks);
    ``include_past`` adds every request ever handed over, whatever its status now (what the Adoption Tracking page
    lists)."""
    from app.initiatives.i7.recommendations.types import LifecycleStatus
    from app.models.i7_reverse import ReverseApprovalLedger, ReverseConversionRequest, ReverseRecommendation

    statement = select(ReverseConversionRequest)
    if not include_past:
        statement = statement.where(ReverseConversionRequest.status == LifecycleStatus.SAP_EXECUTION_PENDING.value)
    requests = session.execute(statement).scalars().all()
    if not requests:
        return []
    handovers = dict(
        session.execute(
            select(ReverseApprovalLedger.request_id, func.max(ReverseApprovalLedger.timestamp))
            .where(
                ReverseApprovalLedger.request_id.in_([r.id for r in requests]),
                ReverseApprovalLedger.action == "APPROVE",
                ReverseApprovalLedger.new_status == LifecycleStatus.SAP_EXECUTION_PENDING.value,
            )
            .group_by(ReverseApprovalLedger.request_id)
        ).all()
    )
    targets = oar_types()
    subjects = []
    for request in requests:
        stamp = handovers.get(request.id)
        if stamp is None:
            continue
        baseline = session.execute(
            select(ReverseRecommendation).where(
                ReverseRecommendation.run_id == request.run_id,
                ReverseRecommendation.sap_material_number == request.sap_material_number,
                ReverseRecommendation.sap_plant_code == request.sap_plant_code,
            )
        ).scalars().first() if request.run_id is not None else None
        subjects.append(
            Subject(
                key=f"{REVERSE_KEY_PREFIX}{request.id}",
                subject_type=ev.STOCK_TO_OAR,
                material=request.sap_material_number,
                plant=request.sap_plant_code,
                handed_off_on=stamp.date(),
                approved=ev.SapValues(),
                baseline=ev.SapValues(
                    baseline.minbe if baseline else None,
                    baseline.mabst if baseline else None,
                    baseline.mrp_type if baseline else None,
                ),
                targets=targets,
                request_id=request.id,
            )
        )
    return subjects


# --- the MARC refresh ------------------------------------------------------------------------------------------------


def latest_marc_refresh(session: Session, at: datetime | None = None) -> datetime | None:
    """When the newest successful whole read of MARC (``MaterialPlantSet``) completed, at or before ``at``."""
    statement = select(func.max(ODataRefreshCompletion.completed_at)).where(
        ODataRefreshCompletion.entity_set == MARC_REFRESH_SET,
        ODataRefreshCompletion.scope == "whole",
    )
    if at is not None:
        statement = statement.where(ODataRefreshCompletion.completed_at <= at)
    value = session.execute(statement).scalar()
    if value is not None and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


# --- one assessment --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Assessment:
    """Where one tracked item stands today."""

    subject: Subject
    observation: ev.Observation
    status: str
    """What to show and store: the best status in the window, or the final verdict."""
    final: bool
    note: str | None
    window_start: date
    window_end: date
    window_open: bool
    counted: bool
    """Whether today's reading counted towards the window."""
    first_partial_on: date | None
    adopted_on: date | None
    refresh_at: datetime | None
    current: ev.SapValues | None
    baseline: ev.SapValues
    detail: str

    @property
    def pending(self) -> bool:
        """Still waiting for SAP: not final and nothing adopted yet."""
        return not self.final and self.status == ev.UNKNOWN

    @property
    def already_satisfied(self) -> bool:
        return self.note == ALREADY_SATISFIED


def summary_for(session: Session, key: str, handed_off_on: date | None = None) -> SapAdoptionResult | None:
    """The newest summary row for ``key`` (an old race could once have left two), for the hand-over on ``handed_off_on``.

    A recommendation id is stable per material-plant (``REC-STD-<material>-<plant>``), so the same key is handed over
    again when a later run's recommendation for that material-plant is approved. A summary whose ``window_start`` is a
    different day belongs to that EARLIER hand-over: ``None`` is returned, so the new hand-over is tracked from scratch
    (and gets its own summary row) instead of inheriting -- or being skipped by -- the earlier, finalised result. A row
    written before the current-value check (no ``window_start``) still matches, as before.
    """
    summary = session.execute(
        select(SapAdoptionResult).where(SapAdoptionResult.recommendation_id == key).order_by(SapAdoptionResult.id.desc())
    ).scalars().first()
    if (
        summary is not None
        and handed_off_on is not None
        and summary.window_start is not None
        and summary.window_start != handed_off_on
    ):
        return None
    return summary


def _stored_baseline(summary: SapAdoptionResult | None, subject: Subject) -> ev.SapValues:
    """The baseline captured at the first check -- never overwritten -- or the subject's own when none is stored."""
    if summary is not None and summary.subject_type is not None:
        return ev.SapValues(summary.baseline_rop, summary.baseline_max_stock, summary.baseline_mrp_type)
    return subject.baseline


def _stored_best(summary: SapAdoptionResult | None) -> str | None:
    """The best status already recorded. A row from before this check counts only when it says ADOPTED."""
    if summary is None:
        return None
    if summary.subject_type is None:
        return ev.ADOPTED if summary.status == ev.ADOPTED else None
    return summary.status if summary.status in ev.RANK else None


def assess(
    session: Session,
    subject: Subject,
    today: date,
    window_days: int,
    *,
    reader: PlanningValuesReader,
    refresh_at: datetime | None,
    summary: SapAdoptionResult | None = None,
) -> Assessment:
    """Today's standing for ``subject``. Reads SAP's current values and the stored summary; writes nothing."""
    window_start = subject.handed_off_on
    window_end = window_start + timedelta(days=window_days)
    window_open = today <= window_end
    baseline = _stored_baseline(summary, subject)

    raw = reader.current(subject.material, subject.plant)
    current = (
        None if raw is None
        else ev.SapValues(_decimal(raw.get("minbe")), _decimal(raw.get("mabst")), (raw.get("mrp_type") or None))
    )
    if subject.subject_type == ev.STOCK_TO_OAR:
        observation = ev.evaluate_stock_to_oar(
            oar_types=subject.targets or frozenset(), baseline_mrp_type=baseline.mrp_type, current=current,
        )
    else:
        observation = ev.evaluate_parameters(
            approved=subject.approved, baseline=baseline, current=current, min_max_types=subject.targets,
        )

    counted = (refresh_at.date() <= window_end) if refresh_at is not None else (today <= window_end + timedelta(days=1))
    best = _stored_best(summary)
    if counted:
        best = ev.better(best, observation.status)

    first_partial_on = summary.first_partial_on if summary is not None and summary.subject_type else None
    if counted and observation.status == ev.PARTIALLY_ADOPTED and first_partial_on is None:
        first_partial_on = today
    adopted_on = summary.adopted_on if summary is not None and summary.status == ev.ADOPTED else None

    note: str | None = None
    if observation.already_satisfied:
        status, final, note, adopted_on = ev.ADOPTED, True, ALREADY_SATISFIED, None
        sentence = ""
    elif best == ev.ADOPTED:
        status, final = ev.ADOPTED, True
        adopted_on = adopted_on or today
        sentence = (
            f"Full adoption first detected on {_day(adopted_on)}, from the nightly copy of SAP's MARC "
            "(SAP's exact change time is not known)."
        )
    elif window_open:
        status, final = (ev.PARTIALLY_ADOPTED if best == ev.PARTIALLY_ADOPTED else ev.UNKNOWN), False
        sentence = f"The check window is open until {_day(window_end)}; SAP is checked again every night."
    elif refresh_at is None or refresh_at.date() <= window_end:
        status, final, note = (ev.PARTIALLY_ADOPTED if best == ev.PARTIALLY_ADOPTED else ev.UNKNOWN), False, AWAITING_REFRESH
        sentence = (
            f"The check window closed on {_day(window_end)}; waiting for a MARC refresh after it "
            "before the result is final."
        )
    elif best == ev.PARTIALLY_ADOPTED:
        status, final = ev.PARTIALLY_ADOPTED, True
        sentence = f"The check window closed on {_day(window_end)} with SAP close to, but not at, the approved values."
    elif observation.status == ev.UNKNOWN:
        status, final, note = ev.UNKNOWN, False, NO_MARC_ROW
        sentence = "SAP has no MARC row for this material-plant; checked again every night."
    else:
        status, final = ev.NOT_ADOPTED, True
        sentence = f"The check window closed on {_day(window_end)} without the approved values in SAP."

    if best == ev.PARTIALLY_ADOPTED and first_partial_on and observation.status != ev.PARTIALLY_ADOPTED and not observation.already_satisfied:
        sentence = f"Partial adoption was seen on {_day(first_partial_on)}. " + sentence
    detail = "\n".join(part for part in (observation.detail, sentence) if part)

    return Assessment(
        subject=subject, observation=observation, status=status, final=final, note=note,
        window_start=window_start, window_end=window_end, window_open=window_open, counted=counted,
        first_partial_on=first_partial_on, adopted_on=adopted_on, refresh_at=refresh_at, current=current,
        baseline=baseline, detail=detail,
    )


# --- recording -------------------------------------------------------------------------------------------------------


def checked_on(session: Session, key: str, day: date) -> bool:
    return bool(
        session.execute(
            select(func.count()).select_from(SapAdoptionCheck).where(
                SapAdoptionCheck.tracking_key == key, SapAdoptionCheck.check_date == day
            )
        ).scalar_one()
    )


def _summary_text(pairs: Iterable[tuple[str, str | None]]) -> str:
    return ", ".join(f"{key}={value or ''}" for key, value in pairs)[:500]


def record(session: Session, assessment: Assessment, today: date, now: datetime) -> bool:
    """Write today's history row and update the summary. Returns ``False`` (writing nothing) when today's row exists."""
    subject = assessment.subject
    if checked_on(session, subject.key, today):
        return False
    current = assessment.current or ev.SapValues()
    baseline = assessment.baseline
    targets = ",".join(sorted(subject.targets)) if subject.targets else None
    session.add(
        SapAdoptionCheck(
            tracking_key=subject.key, subject_type=subject.subject_type, sap_material_number=subject.material,
            sap_plant_code=subject.plant, check_date=today, checked_at=now, marc_refresh_at=assessment.refresh_at,
            current_rop=current.rop, current_max_stock=current.max_stock, current_mrp_type=current.mrp_type,
            marc_row_found=assessment.current is not None,
            baseline_rop=baseline.rop, baseline_max_stock=baseline.max_stock, baseline_mrp_type=baseline.mrp_type,
            approved_rop=subject.approved.rop, approved_max_stock=subject.approved.max_stock, target_mrp_types=targets,
            observed_status=assessment.observation.status, detail=assessment.observation.detail[:500] or None,
        )
    )

    summary = summary_for(session, subject.key, subject.handed_off_on)
    if summary is None:
        summary = SapAdoptionResult(recommendation_id=subject.key)
        session.add(summary)
    if summary.subject_type is None:
        # The first check by this method: the baseline and targets are captured now and never overwritten.
        summary.subject_type = subject.subject_type
        summary.baseline_rop, summary.baseline_max_stock, summary.baseline_mrp_type = baseline.rop, baseline.max_stock, baseline.mrp_type
        summary.approved_rop, summary.approved_max_stock = subject.approved.rop, subject.approved.max_stock
        summary.target_mrp_types = targets
    summary.request_id = subject.request_id
    summary.sap_material_number, summary.sap_plant_code = subject.material, subject.plant
    summary.window_start, summary.window_end = assessment.window_start, assessment.window_end
    summary.status = assessment.status
    summary.last_observed_status = assessment.observation.status
    summary.first_partial_on = assessment.first_partial_on
    summary.adopted_on = assessment.adopted_on
    summary.finalised_on = today if assessment.final else None
    summary.outcome_note = assessment.note
    summary.last_checked_at = now
    summary.evaluated_at = now
    summary.marc_refresh_at = assessment.refresh_at
    fields = assessment.observation.fields
    summary.expected_fields = _summary_text((f.key, f.approved) for f in fields)
    summary.observed_fields = _summary_text((f.key, f.current) for f in fields)
    summary.matched_fields = ", ".join(assessment.observation.matched)[:255]
    summary.mismatched_fields = ", ".join(assessment.observation.mismatched)[:255]
    summary.detail = assessment.detail[:500]
    session.commit()
    return True
