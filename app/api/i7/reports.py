"""I07 Quarterly Deep-Dive Report -- API endpoints.

Thin translation layer only. All aggregation lives in
``app.initiatives.i7.reporting.service.generate_quarterly_report``; all
persistence in ``app.initiatives.i7.reporting.repository``; this router never
computes a figure itself.

**Generation is synchronous.** There is no job queue or background-task
infrastructure anywhere in this codebase (confirmed: no celery, no
apscheduler). ``POST /reports/quarterly/generate`` runs
``generate_quarterly_report`` in the request/response cycle and persists the
result before responding -- timed during this session's own end-to-end smoke
test at roughly 40-50 seconds against the current data volumes (226,930
``i7_recommendation`` rows). That is slow for a typical API call but still
well inside a normal HTTP request timeout (and Azure App Service's default),
so a synchronous call remains the correct scope today rather than a
background-task workaround this codebase has no infrastructure for -- a
caller (frontend or curl) should be built expecting a multi-second-to-
roughly-a-minute response, not an instant one. The
``status`` field on every response (``GenerationStatus``: PENDING/RUNNING/
COMPLETED/FAILED) and the dedicated ``GET .../status`` polling endpoint exist
so the API shape does not need to change if generation later becomes
asynchronous -- a frontend that already polls for COMPLETED needs no update
when/if a real async path is introduced.

**Idempotency** is enforced one layer down: ``repository.save_report`` upserts
by ``quarter`` alone (see that module's docstring), so calling
``POST .../generate`` twice for the same quarter overwrites the one row for
that quarter rather than creating a second.

**No in-process scheduler calls this endpoint.** Nothing inside this
application process invokes ``POST /reports/quarterly/generate`` on a
schedule -- the trigger is external (see ``app/reporting/generate_quarterly.py``
and ``docs/quarterly-report-scheduling.md``). ``quarter`` on the request is
optional specifically so that external trigger never has to compute a
quarter itself: omitted, the server resolves the latest *closed* calendar
quarter via ``app.initiatives.i7.reporting.period.latest_closed_quarter`` and
reports which one it picked in the response's ``metadata.quarter`` (and in
the ``quarter_source`` log field). Retrying this call is always safe, by the
same idempotency guarantee above.
"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.i7.deps import get_session
from app.core.logging import get_logger
from app.initiatives.i7.reporting.report_export import build_quarterly_report_workbook
from app.initiatives.i7.reporting.period import (
    is_period_complete,
    latest_closed_quarter,
    recent_quarters,
    resolve_quarter,
)
from app.initiatives.i7.reporting.repository import get_report, is_final, list_reports, save_report
from app.initiatives.i7.reporting.service import generate_quarterly_report
from app.schemas.i7.errors import bad_request, not_found
from app.schemas.i7.recommendations import RecommendationListResponse
from app.schemas.i7.reports import (
    GenerateReportRequest,
    GenerationStatus,
    GenerationStatusResponse,
    QuarterlyReport,
    QuarterlyReportListItem,
    QuarterlyReportListResponse,
    QuarterPeriod,
    QuarterPeriodsResponse,
)

router = APIRouter(tags=["i7-reports"])

logger = get_logger(__name__)

MAX_LIST_LIMIT = 50
MAX_PERIODS = 20


def _today() -> date:
    """Today's date for the periods list -- a function so a test can move it without touching the OS clock."""
    return date.today()


@router.get(
    "/reports/quarterly",
    response_model=QuarterlyReportListResponse,
    summary="List generated I07 Quarterly Deep-Dive Reports",
    description="Summaries only (quarter/status/generated_at/report_id) -- "
    "no report_json. Registered before the /{quarter} routes so 'quarterly' "
    "itself is never read as a path with no quarter.",
)
def list_quarterly_reports(
    session: Annotated[Session, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 20,
) -> QuarterlyReportListResponse:
    summaries = list_reports(session, limit=limit)
    return QuarterlyReportListResponse(
        items=[QuarterlyReportListItem.from_summary(s) for s in summaries],
        total=len(summaries),
    )


@router.get(
    "/reports/quarterly/periods",
    response_model=QuarterPeriodsResponse,
    summary="The report quarters a client may offer, newest first",
    description="The current quarter and the ones before it, with their dates, on the pipeline cycle built from "
    "I7_PIPELINE_QUARTERLY_MONTHS / _DAY -- so a client never computes a quarter itself. Registered before the "
    "/{quarter} routes so 'periods' is never read as a quarter.",
)
def list_quarter_periods(
    count: Annotated[int, Query(ge=1, le=MAX_PERIODS)] = 6,
) -> QuarterPeriodsResponse:
    today = _today()
    items = []
    for quarter in recent_quarters(today, count):
        start, end = resolve_quarter(quarter)
        items.append(
            QuarterPeriod(quarter=quarter, period_start=start, period_end=end, closed=is_period_complete(end, today))
        )
    return QuarterPeriodsResponse(current=items[0].quarter, latest_closed=latest_closed_quarter(today), items=items)


@router.post(
    "/reports/quarterly/generate",
    response_model=QuarterlyReport,
    summary="Generate (or regenerate) the I07 Quarterly Deep-Dive Report",
    description="Synchronous: runs the aggregation and persists the result "
    "before responding (see module docstring for why). Idempotent per "
    "quarter -- calling this twice for the same quarter overwrites that "
    "quarter's one row rather than creating a duplicate. ``quarter`` is "
    "optional -- omit it (or POST an empty body) to generate the latest "
    "*closed* quarter, which is what an external scheduler should "
    "call so it never has to compute a quarter itself (see "
    "``period.latest_closed_quarter``). The response's "
    "``metadata.quarter`` always says which quarter actually ran. A quarter that has closed and already has its "
    "final report (generated after the quarter ended) is frozen: the saved report is returned unchanged, never "
    "recomputed, so a later manual pipeline run cannot change a closed quarter's figures.",
)
def generate_quarterly_report_endpoint(
    request: GenerateReportRequest, session: Annotated[Session, Depends(get_session)]
) -> QuarterlyReport:
    if request.quarter is None:
        quarter = latest_closed_quarter()
        quarter_source = "latest_closed"
    else:
        quarter = request.quarter
        quarter_source = "explicit"

    logger.info(
        "i7.api.reports.generate.start",
        extra={"quarter": quarter, "quarter_source": quarter_source},
    )
    try:
        resolve_quarter(quarter)
    except ValueError as exc:
        raise bad_request("INVALID_QUARTER", str(exc), quarter=quarter) from exc
    existing = get_report(session, quarter)
    if is_final(existing):
        # Frozen: a closed quarter's final report is never recomputed or overwritten.
        logger.info(
            "i7.api.reports.generate.frozen",
            extra={"quarter": quarter, "quarter_source": quarter_source},
        )
        return QuarterlyReport.from_report_json(existing.report_json)

    try:
        report = generate_quarterly_report(session, quarter)
    except ValueError as exc:
        raise bad_request("INVALID_QUARTER", str(exc), quarter=quarter) from exc

    try:
        save_report(session, quarter, report, status="COMPLETED")
        session.commit()
    except Exception as exc:
        session.rollback()
        # Best-effort failure record -- a FAILED row still needs a valid
        # QuarterlyReport payload per save_report's contract, so the
        # successfully-generated (but not yet persisted) report is reused
        # rather than fabricating a placeholder.
        try:
            save_report(session, quarter, report, status="FAILED", error=str(exc))
            session.commit()
        except Exception:
            session.rollback()
        logger.info(
            "i7.api.reports.generate.failed",
            extra={"quarter": quarter, "quarter_source": quarter_source},
        )
        raise

    logger.info(
        "i7.api.reports.generate.done",
        extra={"quarter": quarter, "quarter_source": quarter_source},
    )
    return report


@router.get(
    "/reports/quarterly/{quarter}/status",
    response_model=GenerationStatusResponse,
    summary="Generation status for one quarter",
    description="For a frontend polling loop -- kept as its own endpoint even "
    "though generation is synchronous today, so the API shape is ready for an "
    "async implementation without a breaking change. Registered before the "
    "bare /{quarter} route so 'status' is never read as a quarter value.",
)
def get_quarterly_report_status(
    quarter: str, session: Annotated[Session, Depends(get_session)]
) -> GenerationStatusResponse:
    row = get_report(session, quarter)
    if row is None:
        return GenerationStatusResponse(quarter=quarter, status=GenerationStatus.PENDING)
    return GenerationStatusResponse(
        quarter=quarter,
        status=GenerationStatus(row.status),
        report_id=row.id,
        generated_at=row.generated_at,
        error=row.error,
    )


@router.get(
    "/reports/quarterly/{quarter}/export",
    summary="Raw/detail Excel export for one quarter",
    description="NOT the management report -- that is the JSON GET below, "
    "which the frontend renders. This is a secondary openpyxl-built workbook "
    "of the row-level detail behind Section 12's baseline comparison, for a "
    "reader who wants a spreadsheet. Registered before the bare /{quarter} "
    "route so 'export' is never read as a quarter value.",
    responses={404: {"description": "Report not found or not yet generated"}},
)
def export_quarterly_report(
    quarter: str, session: Annotated[Session, Depends(get_session)]
) -> StreamingResponse:
    row = get_report(session, quarter)
    if row is None or row.report_json is None:
        raise not_found(
            "REPORT_NOT_FOUND",
            "Report was not found or has not been generated yet.",
            quarter=quarter,
        )
    report = QuarterlyReport.from_report_json(row.report_json)
    workbook = build_quarterly_report_workbook(report, session)
    filename = f"i7-quarterly-report-{quarter.replace(' ', '_')}.xlsx"
    return StreamingResponse(
        workbook,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


#: The material lists' largest page, the Recommendations list's own limit.
MAX_MATERIALS_PAGE = 200


@router.get(
    "/reports/quarterly/{quarter}/materials",
    response_model=RecommendationListResponse,
    summary="One page of a quarterly report's material list (frozen once the report is final)",
    description="The rows behind the report's tables, PDF and Min-Max dialog, in the Recommendations list's shape. "
    "For a FINAL report these are the rows saved with it -- as they stood at the quarter's end, status included -- so "
    "nothing that happens after the quarter closed changes them. Otherwise (a report still in progress, or one "
    "finalised before lists were saved) the live list over the quarter. Header X-Report-Materials says which "
    "(frozen | live). The list follows from the filters, as on the page: type=oar + conversion_eligibility=ELIGIBLE + "
    "has_recommended is the eligible OAR list; adopted_in_sap the adopted one; none of them the period's newest.",
)
def get_quarterly_report_materials(
    quarter: str,
    response: Response,
    session: Annotated[Session, Depends(get_session)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_MATERIALS_PAGE)] = 50,
    sort_desc: bool = True,
    demand_type: Annotated[Literal["oar", "stock_item"] | None, Query(alias="type")] = None,
    conversion_eligibility: Literal["ELIGIBLE"] | None = None,
    has_recommended: bool = False,
    adopted_in_sap: bool = False,
    search: str | None = None,
    status_group: Literal["Pending Review", "In Approval", "Returned", "Approved", "Rejected", "Implemented", "Closed"] | None = None,
) -> RecommendationListResponse:
    from app.initiatives.i7.reporting import frozen_materials

    try:
        period_start, period_end = resolve_quarter(quarter)
    except ValueError as exc:
        raise bad_request("INVALID_QUARTER", str(exc), quarter=quarter) from exc
    filters = dict(
        demand_type=demand_type, conversion_eligibility=conversion_eligibility, has_recommended=has_recommended,
        adopted_in_sap=adopted_in_sap, search=search, status_group=status_group,
    )
    if frozen_materials.is_frozen(session, quarter):
        response.headers["X-Report-Materials"] = "frozen"
        try:
            items, total = frozen_materials.frozen_page(
                session, quarter, page=page, page_size=page_size, sort_desc=sort_desc, **filters
            )
        except ValueError as exc:
            raise bad_request("UNSUPPORTED_FILTER", str(exc), quarter=quarter) from exc
        return RecommendationListResponse(items=items, total=total, page=page, page_size=page_size)

    # Not frozen: the live list over the quarter, with the report's own population rule.
    from app.api.i7.recommendations import list_recommendations

    response.headers["X-Report-Materials"] = "live"
    return list_recommendations(
        session=session, page=page, page_size=page_size, sort="generated_at", sort_desc=sort_desc,
        generated_from=datetime.combine(period_start, time.min, tzinfo=timezone.utc),
        generated_to=datetime.combine(period_end + timedelta(days=1), time.min, tzinfo=timezone.utc),
        latest_in_period=True, demand_type=demand_type, conversion_eligibility=conversion_eligibility,
        has_recommended=has_recommended, adopted_in_sap=adopted_in_sap, search=search, status_group=status_group,
    )


@router.get(
    "/reports/quarterly/{quarter}",
    response_model=QuarterlyReport,
    summary="Get one quarter's full I07 Quarterly Deep-Dive Report",
    description="The full report body (all 14 sections) -- the management "
    "report the frontend renders. 404 if this quarter has never been "
    "generated.",
    responses={404: {"description": "Report not found or not yet generated"}},
)
def get_quarterly_report(
    quarter: str, session: Annotated[Session, Depends(get_session)]
) -> QuarterlyReport:
    row = get_report(session, quarter)
    if row is None or row.report_json is None:
        raise not_found(
            "REPORT_NOT_FOUND",
            "Report was not found or has not been generated yet.",
            quarter=quarter,
        )
    return QuarterlyReport.from_report_json(row.report_json)
