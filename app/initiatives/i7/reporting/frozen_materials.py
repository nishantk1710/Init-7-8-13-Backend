"""A final quarterly report's material lists, saved with it so the closed quarter can no longer change.

The report's headline figures are stored in ``report_json`` when the report is saved. Its material lists -- the
"Current vs recommended" table of eligible OAR materials, the "Adopted recommendations" table, the Min-Max dialog, the
PDF tables and the Excel sheets -- used to be read live from ``i7_recommendation`` every time the report was opened, so
an approval or an SAP adoption in the NEXT quarter showed up in this quarter's tables (with today's status), and the
tables could contradict the stored figures.

When a report is saved as FINAL (``repository.is_final``) the rows of those lists are saved with it, as they stood at
the quarter's end, in ``i7_quarterly_report_material`` -- once, in the same transaction as the report:

* **which rows**: EVERY recommendation of the report -- the quarter's whole population
  (``kpi_definitions.newest_in_period_ids``: the newest of each material-plant generated in it, plus those carried
  forward into it), each flagged with the lists it is in (eligible OAR, adopted by the quarter's end, and whether the
  report's tables list it at all);
* **status at the quarter's end**, not today's: replayed from the append-only approval history;
* **adopted by the quarter's end**: an ADOPTED adoption result dated on or before the quarter's last day (an adoption
  next quarter is next quarter's);
* **the row itself** exactly as ``GET /recommendations`` returns it (``api.i7.recommendations.summaries_for``), with
  that status.

The API (``GET /reports/quarterly/{quarter}/materials``) and the Excel export read these rows for a frozen report, and
the live list for one that is not final yet. Nothing ever updates or deletes a frozen row.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.initiatives.i7.kpi_formulas.working_capital import ELIGIBLE
from app.initiatives.i7.reporting import kpi_definitions
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation, SapAdoptionResult
from app.models.i7_reporting import QuarterlyReportMaterial, QuarterlyReportRecord
from app.schemas.i7.recommendations import RecommendationSummary

logger = get_logger(__name__)

#: Keys per ``IN (...)`` list: well under SQL Server's 2,100 parameters per statement.
_BATCH = 1000


def _batches(values: Sequence, size: int = _BATCH) -> Iterator[Sequence]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _utc(value: datetime) -> datetime:
    """Comparable timestamps: SQLite hands back naive values, SQL Server aware ones."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _filters(**chosen) -> Select:
    from app.api.i7.recommendations import _apply_filters, _not_smooth

    base = dict(
        status=None, plant=None, material=None, demand_class=None, is_oar=None, confidence=None, criticality=None,
        generated_from=None, generated_to=None,
    )
    base.update(chosen)
    return _apply_filters(select(Recommendation.id), **base).where(_not_smooth())


def _ids(session: Session, statement: Select) -> set[int]:
    return set(session.execute(statement).scalars())


# --- as at the quarter's end ---------------------------------------------------------------------------------


def status_at_period_end(session: Session, rows: Iterable[Recommendation], exclusive_end: date) -> dict[int, str]:
    """Each row's status on the quarter's last day, replayed from the approval history (append-only).

    Only the history of the row itself counts -- entries for its label dated from its own generation on (the label
    is shared with older rows of the same material-plant). The last entry before the quarter's end gives the status
    then; with none, but some after it, the status before the first of those; with no history, the row's status.
    """
    rows = list(rows)
    end = datetime.combine(exclusive_end, time.min, tzinfo=timezone.utc)
    history: dict[str, list[ApprovalLedgerEntry]] = defaultdict(list)
    labels = sorted({row.recommendation_id for row in rows})
    for batch in _batches(labels):
        for entry in session.execute(
            select(ApprovalLedgerEntry)
            .where(ApprovalLedgerEntry.recommendation_id.in_(batch))
            .order_by(ApprovalLedgerEntry.timestamp, ApprovalLedgerEntry.id)
        ).scalars():
            history[entry.recommendation_id].append(entry)

    statuses: dict[int, str] = {}
    for row in rows:
        own = [e for e in history.get(row.recommendation_id, []) if _utc(e.timestamp) >= _utc(row.generated_at)]
        before = [e for e in own if _utc(e.timestamp) < end]
        after = [e for e in own if _utc(e.timestamp) >= end]
        if before:
            statuses[row.id] = before[-1].new_status
        elif after:
            statuses[row.id] = after[0].previous_status
        else:
            statuses[row.id] = row.status
    return statuses


def adoption_by_period_end(session: Session, rows: Iterable[Recommendation], exclusive_end: date) -> dict[int, date | None]:
    """Rows SAP had adopted by the quarter's last day (an ADOPTED adoption result), and the day when known.

    Only a result for the row's own hand-over counts: its tracking window started on or after the row was generated
    (the label is shared with older rows of the same material-plant, whose adoptions are theirs). The day is
    ``adopted_on`` (the nightly check's detection day); a result without it (written before the current-value check
    existed, or SAP already held the values) is placed by when it became final, else when it was evaluated.
    """
    rows = list(rows)
    end = datetime.combine(exclusive_end, time.min, tzinfo=timezone.utc)
    results: dict[str, list[SapAdoptionResult]] = defaultdict(list)
    for batch in _batches(sorted({row.recommendation_id for row in rows})):
        for result in session.execute(
            select(SapAdoptionResult).where(
                SapAdoptionResult.recommendation_id.in_(batch), SapAdoptionResult.status == "ADOPTED"
            )
        ).scalars():
            results[result.recommendation_id].append(result)

    adopted: dict[int, date | None] = {}
    for row in rows:
        generated_on = _utc(row.generated_at).date()
        for result in results.get(row.recommendation_id, []):
            if result.window_start is not None and result.window_start < generated_on:
                continue  # an older row's hand-over
            if result.adopted_on is not None:
                in_time, day = result.adopted_on < exclusive_end, result.adopted_on
            elif result.finalised_on is not None:
                in_time, day = result.finalised_on < exclusive_end, None
            else:
                in_time, day = result.evaluated_at is not None and _utc(result.evaluated_at) < end, None
            if in_time:
                adopted[row.id] = day
                break
    return adopted


# --- freezing ------------------------------------------------------------------------------------------------


def freeze_materials(session: Session, record: QuarterlyReportRecord) -> int:
    """Save every recommendation of the final report with it (once). Returns the number of rows saved; 0 when they were
    already saved. Runs in the caller's transaction: the report and its rows are committed together or not at all.

    Works through the population in batches, so a quarter of tens of thousands of material-plants is never held in
    memory at once."""
    if record.materials_frozen_at is not None:
        return 0
    from app.api.i7.recommendations import summaries_for

    start, exclusive_end = record.period_start, record.period_end + timedelta(days=1)
    population = kpi_definitions.newest_in_period_ids(start, exclusive_end)
    all_ids = sorted(_ids(session, select(Recommendation.id).where(Recommendation.id.in_(population))))
    # Which lists each row is in, decided by the live lists' own filters at the moment of freezing.
    listed = _ids(session, _filters().where(Recommendation.id.in_(population)))
    eligible = _ids(
        session,
        _filters(demand_type="oar", has_recommended=True, conversion_eligibility=ELIGIBLE).where(
            Recommendation.id.in_(population)
        ),
    )
    ever_adopted = _ids(session, _filters(adopted_in_sap=True).where(Recommendation.id.in_(population)))

    saved = adopted_count = 0
    for batch in _batches(all_ids):
        rows = list(session.execute(select(Recommendation).where(Recommendation.id.in_(batch))).scalars())
        adopted = adoption_by_period_end(session, (r for r in rows if r.id in ever_adopted), exclusive_end)
        statuses = status_at_period_end(session, rows, exclusive_end)
        type_oar = _ids(session, _filters(demand_type="oar").where(Recommendation.id.in_(batch)))
        type_stock_item = _ids(session, _filters(demand_type="stock_item").where(Recommendation.id.in_(batch)))
        for part in _batches(rows, 500):
            for row, summary in zip(part, summaries_for(session, list(part))):
                status = statuses[row.id]
                session.add(
                    QuarterlyReportMaterial(
                        quarter=record.quarter,
                        recommendation_row_id=row.id,
                        sap_material_number=row.sap_material_number,
                        sap_plant_code=row.sap_plant_code,
                        generated_at=row.generated_at,
                        status_at_period_end=status,
                        adopted_by_period_end=row.id in adopted,
                        adopted_on=adopted.get(row.id),
                        in_eligible_oar=row.id in eligible,
                        in_lists=row.id in listed,
                        type_oar=row.id in type_oar,
                        type_stock_item=row.id in type_stock_item,
                        search_text=f"{row.sap_material_number} {summary.description or ''}".lower()[:400],
                        payload=summary.model_copy(update={"status": status}).model_dump_json(),
                    )
                )
        saved += len(rows)
        adopted_count += len(adopted)
        session.flush()
        for row in rows:
            session.expunge(row)  # the wide recommendation rows are not needed again
    record.materials_frozen_at = record.generated_at
    session.flush()
    logger.info(
        "i7.reporting.quarterly.materials_frozen",
        extra={"quarter": record.quarter, "rows": saved, "eligible_oar": len(eligible), "adopted": adopted_count},
    )
    return saved


# --- reading ---------------------------------------------------------------------------------------------------


def is_frozen(session: Session, quarter: str) -> bool:
    frozen_at = session.execute(
        select(QuarterlyReportRecord.materials_frozen_at).where(QuarterlyReportRecord.quarter == quarter)
    ).scalar_one_or_none()
    return frozen_at is not None


def _frozen_query(
    quarter: str,
    *,
    demand_type: str | None = None,
    conversion_eligibility: str | None = None,
    has_recommended: bool = False,
    adopted_in_sap: bool = False,
    search: str | None = None,
    status_group: str | None = None,
) -> Select:
    """The saved rows matching the filters the report's tables send. Which list a request is for follows from them:
    eligible OAR (type=oar + ELIGIBLE + has_recommended), adopted (adopted_in_sap), else every recommendation the
    report's tables list."""
    from app.api.i7.recommendations import STATUS_GROUPS
    from app.shared.search_words import search_words

    m = QuarterlyReportMaterial
    statement = select(m).where(m.quarter == quarter, m.in_lists)
    eligible_list = conversion_eligibility == ELIGIBLE and has_recommended
    if eligible_list:
        statement = statement.where(m.in_eligible_oar)
    elif conversion_eligibility is not None or has_recommended:
        raise ValueError("a saved report keeps only its eligible OAR list: conversion_eligibility=ELIGIBLE with has_recommended")
    if adopted_in_sap:
        statement = statement.where(m.adopted_by_period_end)
    if demand_type == "oar":
        statement = statement.where(m.type_oar)
    elif demand_type == "stock_item":
        statement = statement.where(m.type_stock_item)
    elif demand_type is not None:
        raise ValueError(f"a saved report's lists filter by type oar or stock_item only, not {demand_type!r}")
    if status_group is not None:
        if status_group not in STATUS_GROUPS:
            raise ValueError(f"unknown status group {status_group!r}")
        if status_group == "Pending Review":
            others = tuple(raw for name, raws in STATUS_GROUPS.items() if name != status_group for raw in raws)
            statement = statement.where(m.status_at_period_end.not_in(others))
        else:
            statement = statement.where(m.status_at_period_end.in_(STATUS_GROUPS[status_group]))
    for word in search_words(search):
        statement = statement.where(m.search_text.contains(word, autoescape=True))
    return statement


def frozen_page(
    session: Session, quarter: str, *, page: int, page_size: int, sort_desc: bool = True, **filters
) -> tuple[list[RecommendationSummary], int]:
    """One page of a saved list, newest first (the only order the report's tables use), and the total."""
    statement = _frozen_query(quarter, **filters)
    total = session.execute(select(func.count()).select_from(statement.subquery())).scalar_one()
    m = QuarterlyReportMaterial
    order = (m.generated_at.desc(), m.recommendation_row_id.desc()) if sort_desc else (m.generated_at, m.recommendation_row_id)
    rows = session.execute(statement.order_by(*order).offset((page - 1) * page_size).limit(page_size)).scalars()
    return [RecommendationSummary.model_validate_json(row.payload) for row in rows], total


def frozen_rows(session: Session, quarter: str, *, limit: int, **filters) -> list[RecommendationSummary]:
    """A whole saved list (up to ``limit``), newest first -- for the Excel export."""
    m = QuarterlyReportMaterial
    statement = _frozen_query(quarter, **filters).order_by(m.generated_at.desc(), m.recommendation_row_id.desc()).limit(limit)
    return [RecommendationSummary.model_validate_json(row.payload) for row in session.execute(statement).scalars()]


__all__ = [
    "adoption_by_period_end",
    "freeze_materials",
    "frozen_page",
    "frozen_rows",
    "is_frozen",
    "status_at_period_end",
]
