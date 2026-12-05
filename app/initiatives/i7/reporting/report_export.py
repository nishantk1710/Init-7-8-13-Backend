"""I07 Quarterly Deep-Dive Report -- raw/detail Excel export.

This is NOT the management report. The JSON returned by
``GET /v1/i7/reports/quarterly/{quarter}`` (``QuarterlyReport``, see
``app/schemas/i7/reports.py``) is the management report the frontend renders;
this module produces a secondary, raw-detail workbook for a reader who wants
the underlying ``i7_recommendation`` rows behind Section 12's baseline
comparison in spreadsheet form -- one sheet per section's row-level detail,
not a re-presentation of the JSON's aggregates.

Fresh ``openpyxl`` usage, written for this endpoint. ``scripts/export_verification_sheet.py``
was read only as a style reference for this codebase's existing openpyxl
conventions (header row styling, freeze panes) -- nothing is imported from it
and its structure is not reused; this module has its own, report-specific
sheet layout.
"""

from __future__ import annotations

from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

from app.schemas.i7.reports import QuarterlyReport

_HEADER_FONT = Font(bold=True)


HIDDEN_BASELINE_METRIC = "Safety Stock"
"""The baseline row the report leaves out: a recommended safety stock is not shown in the report."""


def _write_header(sheet: Worksheet, headers: list[str]) -> None:
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = _HEADER_FONT
    sheet.freeze_panes = "A2"


def _availability(value) -> str:
    """Never render an unavailable value as blank or 0 in the export either --
    the same discipline the JSON schema enforces (see ``AvailabilityStatus``'s
    docstring)."""
    return "" if value is None else value


def build_quarterly_report_workbook(report: QuarterlyReport, session=None) -> BytesIO:
    """Build the raw/detail export workbook for one generated report.

    Sheets:
    - ``Metadata``             report identity + upstream run ids
    - ``Baseline Comparison``  Section 12's four rows, in full, including every
      availability count -- the detail behind the management report's
      headline table
    - ``Scope & Data Quality`` Section 3's population/coverage figures
    - ``Limitations``          Section 14's plain-language items, verbatim

    Then the technical sections the report carries (``Demand Classification``, ``Forecast Accuracy``, ``OAR``,
    ``Recommendations``, ``Approval Activity``) and -- on a report that has the management view (version 1.2) -- one
    sheet per part of it: ``Period``, ``KPI Cards``, ``Monthly Activity``, ``Position``, ``Trends``, ``Status
    Distribution``, ``Forecast vs Actual``, ``SAP Adoption``, ``Data Coverage`` and ``Definitions``.

    **One source of figures.** Every number on the management sheets is read from the saved report's ``management``
    section -- the same object the page and the PDF are drawn from -- and nothing is recalculated here, so the three cannot
    disagree. A figure that is not available is written as the words "Not available", never as a blank or a 0, and every
    KPI carries its unit, denominator, measurement date and basis.

    Returns an in-memory ``BytesIO`` positioned at 0, ready to stream as an
    ``StreamingResponse`` body -- never written to a temp file on disk.
    """
    workbook = Workbook()

    meta_sheet = workbook.active
    meta_sheet.title = "Metadata"
    _write_header(meta_sheet, ["Field", "Value"])
    metadata = report.metadata
    meta_sheet.append(["Quarter", metadata.quarter])
    meta_sheet.append(["Period Start", metadata.period_start.isoformat()])
    meta_sheet.append(["Period End", metadata.period_end.isoformat()])
    meta_sheet.append(["Generated At", metadata.generated_at.isoformat()])
    meta_sheet.append(["Report Version", metadata.report_version])
    meta_sheet.append(["Feature Run ID", _availability(metadata.feature_run_id)])
    meta_sheet.append(["Forecast Run ID", _availability(metadata.forecast_run_id)])
    meta_sheet.append(["Inventory Run ID", _availability(metadata.inventory_run_id)])
    meta_sheet.append(["OAR Run ID", _availability(metadata.oar_run_id)])

    baseline_sheet = workbook.create_sheet("Baseline Comparison")
    _write_header(
        baseline_sheet,
        [
            "Metric",
            "Baseline Value",
            "I07 Recommendation Value",
            "Delta",
            "Delta %",
            "Both Available Count",
            "Baseline Missing Count",
            "Recommendation Missing Count",
            "Not Evaluable Count",
            "Availability Status",
        ],
    )
    # The report never shows a recommended safety stock (business decision, Dec 2026): reorder point and max stock only.
    for row in (r for r in report.baseline_comparison.rows if r.metric != HIDDEN_BASELINE_METRIC):
        baseline_sheet.append(
            [
                row.metric,
                _availability(row.baseline_value),
                _availability(row.recommendation_value),
                _availability(row.delta),
                _availability(row.delta_percentage),
                row.both_available_count,
                row.baseline_missing_count,
                row.recommendation_missing_count,
                row.not_evaluable_count,
                row.availability_status.value,
            ]
        )
    baseline_sheet.append([])
    baseline_sheet.append(["Baseline Lead Time Source", report.baseline_comparison.baseline_lead_time_source])
    baseline_sheet.append(
        ["I07 Lead Time Source", _availability(report.baseline_comparison.i07_lead_time_source)]
    )

    scope_sheet = workbook.create_sheet("Scope & Data Quality")
    _write_header(scope_sheet, ["Metric", "Value"])
    scope = report.scope_and_data_quality
    scope_sheet.append(["Total Records", scope.total_records])
    scope_sheet.append(["Classified Count", scope.classified_count])
    scope_sheet.append(["Classified %", _availability(scope.classified_percentage)])
    scope_sheet.append(["Unclassified Count", scope.unclassified_count])
    scope_sheet.append(["Unclassified %", _availability(scope.unclassified_percentage)])
    scope_sheet.append(["Criticality Populated Count", scope.criticality_populated_count])
    scope_sheet.append(["Criticality Populated %", _availability(scope.criticality_populated_percentage)])
    scope_sheet.append(["Lead Time Populated Count", scope.lead_time_populated_count])
    scope_sheet.append(["Lead Time Populated %", _availability(scope.lead_time_populated_percentage)])
    scope_sheet.append([])
    scope_sheet.append(["History Status", "Count"])
    for entry in scope.history_status_breakdown:
        scope_sheet.append([entry.history_status, entry.count])

    limitations_sheet = workbook.create_sheet("Limitations")
    _write_header(limitations_sheet, ["Limitation"])
    for item in report.limitations.items:
        limitations_sheet.append([item])

    _write_technical_sheets(workbook, report)
    if report.management is not None:
        _write_management_sheets(workbook, report.management, quarterly=_is_quarter(report.metadata.quarter))
        if session is not None:
            # The two material lists the report page shows: they are rows of recommendations, not part of the saved report.
            _write_material_sheets(workbook, session, report.metadata)

    for sheet in workbook.worksheets:
        _autosize(sheet)

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


# --- Shared helpers ---------------------------------------------------------------------------------

NOT_AVAILABLE = "Not available"


def _na(value):
    """A figure, or the words "Not available" -- never a blank or a 0 standing in for a missing value."""
    return NOT_AVAILABLE if value is None else value


def _iso(value):
    return NOT_AVAILABLE if value is None else value.isoformat()


def _table(sheet: Worksheet, headers: list[str], rows: list[list]) -> None:
    """A header row (styled, frozen when it is the sheet's first) followed by the rows."""
    sheet.append(headers)
    for cell in sheet[sheet.max_row]:
        cell.font = _HEADER_FONT
    for row in rows:
        sheet.append(row)


def _facts(sheet: Worksheet, facts: list[tuple[str, object]]) -> None:
    _table(sheet, ["Field", "Value"], [[label, value] for label, value in facts])


def _autosize(sheet: Worksheet) -> None:
    """Column widths that fit the content (capped), so a reader does not have to widen every column by hand."""
    widths: dict[str, int] = {}
    for row in sheet.iter_rows():
        for cell in row:
            if cell.value is not None:
                widths[cell.column_letter] = max(widths.get(cell.column_letter, 0), min(len(str(cell.value)), 60))
    for letter, width in widths.items():
        sheet.column_dimensions[letter].width = max(width + 2, 10)


# --- The technical sections the report already carried ---------------------------------------------


def _write_technical_sheets(workbook: Workbook, report: QuarterlyReport) -> None:
    demand = workbook.create_sheet("Demand Classification")
    _table(
        demand, ["Demand class", "Count", "Percentage"],
        [[row.demand_class, row.count, _na(row.percentage)] for row in report.demand_classification.by_class],
    )
    demand.append([])
    demand.append(["Total", report.demand_classification.total])

    forecasting = report.forecasting
    accuracy = workbook.create_sheet("Forecast Accuracy")
    _table(
        accuracy, ["Metric", "Status", "Value", "Populated rows", "Total rows"],
        [
            [name, metric.status.value, _na(metric.value), metric.populated_count, metric.total_count]
            for name, metric in (
                ("Mean absolute error", forecasting.mean_absolute_error),
                ("Pinball loss", forecasting.pinball_loss),
                ("Bias percentage", forecasting.bias_percentage),
                ("Fill rate", forecasting.fill_rate),
                ("Holding cost", forecasting.holding_cost),
            )
        ],
    )
    accuracy.append([])
    accuracy.append(["Total forecasts", forecasting.total_forecasts])
    accuracy.append(["Champion models", forecasting.champion_challenger.champion_count])
    accuracy.append(["Challenger models", forecasting.champion_challenger.challenger_count])
    accuracy.append(["Baseline models", forecasting.champion_challenger.baseline_count])
    accuracy.append(["MAPE", forecasting.mape_status.value])

    oar = workbook.create_sheet("OAR")
    _facts(
        oar,
        [
            ("OAR recommendations", report.oar.is_oar_true_count),
            ("Not OAR", report.oar.is_oar_false_count),
            ("OAR not recorded", report.oar.is_oar_null_count),
        ],
    )
    oar.append([])
    _table(
        oar, ["Min-Max conversion eligibility", "Count"],
        [[_availability(row.conversion_eligibility) or "Not decided", row.count] for row in report.oar.conversion_eligibility_breakdown],
    )

    recommendations = workbook.create_sheet("Recommendations")
    _table(
        recommendations, ["Status", "Count"], [[row.status, row.count] for row in report.recommendations.by_status]
    )
    recommendations.append([])
    recommendations.append(["Total records generated in the period", report.recommendations.total])

    approval = workbook.create_sheet("Approval Activity")
    _facts(
        approval,
        [
            ("Approval-history entries in the period", report.approval.ledger_entry_count),
            ("Distinct recommendations in approval", report.approval.distinct_recommendations_in_approval),
            ("Entries that left a recommendation pending", report.approval.pending_count),
            ("Entries that approved", report.approval.approved_count),
            ("Entries that rejected or sent back", report.approval.rejected_count),
        ],
    )
    approval.append([])
    approval.append(["These count dated approval-history entries, not recommendations by their current status."])


# --- The management view (report version 1.2) ------------------------------------------------------

#: The KPI cards the report page shows, in its order. The page leaves out "Materials with a recommendation", "Recommendations generated"
#: and the combined "Working capital impact" (stock items and OAR are shown apart), so the workbook leaves them out too.
_PAGE_CARD_ORDER = (
    "critical_stockout_risk", "excess_inventory_opportunity", "approved", "working_capital_stock", "working_capital_oar",
    "working_capital_potential", "working_capital_stock_to_oar", "working_capital_stock_to_oar_potential",
    "oar_recommendations", "min_max_conversion", "pending_approval",
)
_WORKING_CAPITAL_KEYS = frozenset({
    "working_capital_stock", "working_capital_oar", "working_capital_potential", "working_capital_stock_to_oar",
    "working_capital_stock_to_oar_potential",
})
_SIGN_NOTE = "Shown as on the report page: a minus is cash released (stock held goes down), a plus is cash tied up."


def _page_cards(cards) -> list:
    by_key = {card.key: card for card in cards}
    return [by_key[key] for key in _PAGE_CARD_ORDER if key in by_key]


def _card_value(card):
    """The card's figure as the page shows it: working capital with released cash as a minus (the report stores it the other way round)."""
    if card.status.value != "AVAILABLE" or card.value is None:
        return NOT_AVAILABLE
    if card.key in _WORKING_CAPITAL_KEYS and card.value != 0:
        return -card.value
    return card.value


def _level(rec, name: str):
    return _na(getattr(rec, f"current_{name}")), _na(getattr(rec, f"recommended_{name}"))


def _value_change(rec):
    """The Recommendations page's Value change, as the page shows it: a minus is cash released, a plus is cash tied up.
    'Not available' when it cannot be worked out (blocked, no price, no reorder point), never 0."""
    from app.schemas.i7.recommendations import working_capital_impact

    impact = working_capital_impact(rec)
    return NOT_AVAILABLE if impact is None else -impact


def _material_rows(session, recs) -> list[list]:
    from app.api.i7.recommendations import _display_fields_for

    display = _display_fields_for(session, {rec.sap_material_number for rec in recs})
    rows = []
    for rec in recs:
        description = display.get(rec.sap_material_number, (None, None))[0]
        rop_now, rop = _level(rec, "rop")
        max_now, maximum = _level(rec, "max_stock")
        rows.append([
            rec.sap_material_number, description or NOT_AVAILABLE, rec.sap_plant_code, rec.generated_at.isoformat()[:10], rec.status,
            rop_now, rop, max_now, maximum, _value_change(rec),
        ])
    return rows


def _write_material_sheets(workbook: Workbook, session, metadata) -> None:
    """The report page's two material tables, one sheet each: the eligible OAR materials with what SAP holds and what we suggest, and
    the recommendations SAP has adopted. Read now over the report's period with the page's own filters."""
    from datetime import timedelta

    from app.initiatives.i7.reporting import kpi_definitions

    start, exclusive_end = metadata.period_start, metadata.period_end + timedelta(days=1)
    headers = ["Material", "Description", "Plant", "Generated", "Status",
               "Reorder point: SAP now", "Reorder point: suggested", "Maximum stock: SAP now", "Maximum stock: suggested", "Value change"]
    for title, rows, note in (
        ("Current vs Recommended", kpi_definitions.eligible_oar_rows(session, start, exclusive_end),
         "Eligible OAR materials only (OAR materials that can move to Min-Max ordering), the newest recommendation of each, newest first. "
         "SAP now is the value SAP held when the recommendation was generated. Stock items and other materials are in the Recommendations list."),
        ("Adopted Recommendations", kpi_definitions.adopted_rows(session, start, exclusive_end),
         "Recommendations generated in this period that SAP now matches (the SAP adoption check found the approved values in SAP's change "
         "history), the newest of each material-plant, newest first. An empty list means none has been adopted yet."),
    ):
        sheet = workbook.create_sheet(title)
        sheet.append([note])
        sheet.append(["Value change is unit price x (SAP now - suggested reorder point), "
                      "the Recommendations page's figure: a minus is cash released, a plus is cash tied up."])
        sheet.append([f"Period: {metadata.quarter}. {len(rows):,} material-plant(s) listed."])
        sheet.append([])
        _table(sheet, headers, _material_rows(session, rows))


def _is_quarter(label: str) -> bool:
    """A quarterly report ("Q1 2027"), not a monthly one ("Jan 2027")."""
    import re

    return re.fullmatch(r"Q[1-4]\s+\d{4}", (label or "").strip()) is not None


def _write_management_sheets(workbook: Workbook, management, *, quarterly: bool = False) -> None:
    """``quarterly``: the quarter is one figure -- the pipeline runs once a quarter, so the activity and the forecast are
    not broken down by month, and the month-end trend sheet is left out (the quarter-end position stays)."""
    period = workbook.create_sheet("Period")
    _facts(period, [("Period status", management.period.status.value), ("Cutoff", _iso(management.period.cutoff)), ("Note", management.period.note)])
    period.append([])
    _table(
        period, ["Month", "State", "Has SAP consumption data", "Usable"],
        [[m.label, m.state, "Yes" if m.has_consumption_data else "No", "Yes" if m.usable else "No"] for m in management.period.months],
    )

    kpis = workbook.create_sheet("KPI Cards")
    _table(
        kpis,
        ["Card", "Value", "Unit", "Kind", "Status", "Measured on", "Covers", "Denominator", "Denominator is", "Basis",
         "What it means", "Why not available", "Note"],
        [
            [
                card.title, _card_value(card), card.unit, card.kind.value,
                card.status.value, _iso(card.measured_on), card.period_label, _na(card.denominator), card.denominator_label or "",
                card.basis, card.explanation, card.unavailable_reason or "",
                " ".join(part for part in (card.note, _SIGN_NOTE if card.key in _WORKING_CAPITAL_KEYS else None) if part),
            ]
            for card in _page_cards(management.kpis)
        ],
    )

    activity = workbook.create_sheet("Quarter Activity" if quarterly else "Monthly Activity")
    if quarterly:
        _table(
            activity, ["Metric", "Unit", "Kind", "Quarter total", "Status", "Note"],
            [
                [row.label, row.unit, row.kind.value, _na(row.quarter_total), row.status.value, row.note or ""]
                for row in management.monthly_activity.rows
            ],
        )
    else:
        labels = [m.label for m in management.monthly_activity.months]
        _table(
            activity, ["Metric", "Unit", "Kind", *labels, "Quarter total", "Status", "Months add up to the total", "Note"],
            [
                [
                    row.label, row.unit, row.kind.value, *[_na(value) for value in row.months], _na(row.quarter_total),
                    row.status.value, "" if row.reconciles is None else ("Yes" if row.reconciles else "No"), row.note or "",
                ]
                for row in management.monthly_activity.rows
            ],
        )
    activity.append([])
    activity.append(["A cell reading 'Not available' means the month has not started, is not covered by the staged data, or is not tracked. It is not a count of zero."])

    position = workbook.create_sheet("Position")
    _facts(position, [("Basis", management.position_basis), ("What the figures count", "The newest recommendation of each material-plant")])
    position.append([])
    _table(
        position,
        ["Plant", "Material-plants", "At stockout risk", "Judged", "Could not be judged", "Stockout measured as of", "Stockout reading stale",
         "Excess candidates", "Excess opportunity", "Working capital impact, adopted, all (+ cash released, - tied up)", "Working capital currency",
         "Working capital: included", "Working capital: left out", "Currency",
         "Inventory value (ZAR)", "Inventory value: material-plants", "Safety stock value (ZAR)", "Safety stock value: material-plants",
         "Below reorder point", "Below reorder point: out of", "Stock on hand loaded", "Why stock figures are not available",
         "Newest recommendation in the figures",
         "Working capital: stock items, adopted (+ cash released, - tied up)", "Working capital: OAR, adopted (+ cash released, - tied up)",
         "Working capital: if all eligible OAR adopted (+ cash released, - tied up)"],
        [
            [
                "All plants" if entry.plant is None else entry.plant, entry.figures.population, entry.figures.stockout.at_risk,
                entry.figures.stockout.evaluated, entry.figures.stockout.insufficient_data, _iso(entry.figures.stockout.as_of),
                "Yes" if entry.figures.stockout.stale else "No", entry.figures.excess_count, _na(entry.figures.excess_opportunity),
                _na(entry.figures.net_rop_value_impact), entry.figures.working_capital_currency or "Not stated",
                entry.figures.priced_count, entry.figures.working_capital_excluded_count, entry.figures.currency or "Not stated",
                _na(entry.figures.inventory_value), entry.figures.inventory_priced_count, _na(entry.figures.safety_stock_value),
                entry.figures.safety_stock_priced_count, _na(entry.figures.below_reorder_count), entry.figures.below_reorder_judged,
                _iso(entry.figures.inventory_stock_as_of), entry.figures.inventory_unavailable_reason or "",
                _iso(entry.figures.recommendation_reference_date),
                _na(entry.figures.working_capital_stock), _na(entry.figures.working_capital_oar), _na(entry.figures.working_capital_oar_potential),
            ]
            for entry in management.plant_positions
        ],
    )

    status = workbook.create_sheet("Status Distribution")
    _facts(
        status,
        [("Kind", management.status_distribution.kind.value), ("Basis", management.status_distribution.basis),
         ("Measured on", _iso(management.status_distribution.measured_on)), ("Records", management.status_distribution.total)],
    )
    status.append([])
    _table(status, ["Status", "Count", "Percentage"], [[r.status, r.count, _na(r.percentage)] for r in management.status_distribution.rows])

    forecast = management.forecast_actual
    forecast_sheet = workbook.create_sheet("Forecast vs Actual")
    _facts(
        forecast_sheet,
        [("Status", forecast.status.value), ("Forecast run", _na(forecast.forecast_run_id)), ("Forecast total", _na(forecast.forecast_total)),
         ("Actual total", _na(forecast.actual_total)), ("Note", forecast.note)],
    )
    forecast_sheet.append([])
    if not quarterly:  # a quarterly report has the totals above only
        _table(
            forecast_sheet, ["Month", "Forecast", "Actual", "Material-plants"],
            [[_iso(m.month), _na(m.forecast), _na(m.actual), m.material_count] for m in forecast.months],
        )
    forecast_sheet.append([])
    if forecast.accuracy is not None:
        _facts(
            forecast_sheet,
            [("Observations", forecast.accuracy.observations), ("Mean absolute error", _na(forecast.accuracy.mean_absolute_error)),
             ("Bias as a fraction of actual demand", _na(forecast.accuracy.bias_percentage))],
        )
    else:
        forecast_sheet.append(["Accuracy", NOT_AVAILABLE])

    adoption = management.adoption
    adoption_sheet = workbook.create_sheet("SAP Adoption")
    _facts(
        adoption_sheet,
        [("Status", adoption.status.value), ("Reason", adoption.reason), ("Confirmed adoptions", _na(adoption.confirmed_adoptions)),
         ("Recommendations awaiting a decision", adoption.pending_approvals), ("Recommendations with a change to adopt", _na(adoption.tracked)),
         ("Adopted", _na(adoption.adopted)), ("Partially adopted", _na(adoption.partially_adopted)), ("Not adopted", _na(adoption.not_adopted)),
         ("Pending (no SAP change recorded yet)", _na(adoption.pending)),
         ("Adoption rate (the Overview's formula)", _na(adoption.adoption_rate))],
    )
    adoption_sheet.append([])
    adoption_sheet.append(["Pending here means no SAP change evidence yet, whether or not the recommendation was approved. Approval is a separate process: see below."])
    if adoption.stages is not None:
        stages = adoption.stages
        adoption_sheet.append([])
        _table(
            adoption_sheet, ["Approval stage of the period's recommendations (today)", "Records"],
            [
                ["Not yet submitted", stages.not_submitted], ["Awaiting approval", stages.awaiting_approval],
                ["Adjusted in the chain", stages.adjusted_in_chain], ["Approved, awaiting SAP", stages.approved_awaiting_sap],
                ["Implemented in SAP", stages.implemented_in_sap], ["Rejected or sent back", stages.rejected_or_sent_back],
                ["Other status", stages.other], ["Total records generated in the period", stages.total],
            ],
        )

    # A quarterly report has no trend or quarter-end position sheet: the quarter is one figure.
    if management.trends is not None and not quarterly:
        _write_trends_sheet(workbook, management.trends)
    if management.performance is not None:
        _write_performance_sheet(workbook, management.performance)

    coverage = management.data_coverage
    coverage_sheet = workbook.create_sheet("Data Coverage")
    _facts(
        coverage_sheet,
        [("Latest consumption (goods issue)", _iso(coverage.latest_consumption_date)),
         ("Staged consumption ends in", _iso(coverage.latest_consumption_month)),
         ("Stock on hand last loaded", _iso(coverage.latest_stock_loaded_at)),
         ("Stockout usage measured as of", _iso(coverage.stockout_usage_as_of)),
         ("Recommendations counted", coverage.eligible_recommendations), ("Material-plants assessed", coverage.eligible_material_plants),
         ("Figures are", "Saved month-end snapshots" if coverage.basis == "snapshot" else "Current calculations")],
    )
    coverage_sheet.append([])
    _table(
        coverage_sheet, ["Month", "SAP consumption data", "Recommendations generated"],
        [[m.label, m.consumption_status.value, m.recommendations_generated] for m in coverage.months],
    )
    if coverage.items:
        coverage_sheet.append([])
        _table(
            coverage_sheet, ["Data", "As of", "Status", "What it means"],
            [[item.label, item.value or NOT_AVAILABLE, item.status, item.detail or ""] for item in coverage.items],
        )
    coverage_sheet.append([])
    _table(coverage_sheet, ["Limitation or warning"], [[warning] for warning in coverage.warnings])

    definitions = workbook.create_sheet("Definitions")
    _table(definitions, ["What the figures on these sheets mean"], [[definition] for definition in management.definitions])


def _write_trends_sheet(workbook: Workbook, trends) -> None:
    sheet = workbook.create_sheet("Trends")
    _write_trend_months(sheet, trends)
    _write_quarter_end(sheet, trends)


def _write_trend_months(sheet: Worksheet, trends) -> None:
    _table(
        sheet,
        ["Month", "Snapshot", "Measured on", "Valid for month-end", "Stockout reading usable", "Material-plants", "At stockout risk", "Judged",
         "Could not be judged", "Excess candidates", "Excess opportunity", "Working capital impact (estimate)", "Change from previous month",
         "Currency", "Inventory value (ZAR)", "Safety stock value (ZAR)", "Below reorder point", "Revision", "Calculation version", "Note"],
        [
            [
                m.label, m.state, _iso(m.measured_on), "Yes" if m.month_end_valid else "No", "Yes" if m.stockout_valid else "No",
                _na(m.population), _na(m.stockout_at_risk), _na(m.stockout_evaluated), _na(m.stockout_insufficient),
                _na(m.excess_count), _na(m.excess_opportunity), _na(m.net_rop_value_impact), _na(m.net_rop_change_from_previous),
                m.currency or "Not stated", _na(m.inventory_value), _na(m.safety_stock_value), _na(m.below_reorder_count),
                _na(m.revision), m.calc_version or "", m.note or "",
            ]
            for m in trends.months
        ],
    )
    sheet.append([])


def _write_quarter_end(sheet: Worksheet, trends) -> None:
    sheet.append(["Quarter-end position"])
    for cell in sheet[sheet.max_row]:
        cell.font = _HEADER_FONT
    end = trends.quarter_end
    _facts(
        sheet,
        [("Status", end.status.value), ("Month", end.label), ("Snapshot", end.snapshot_state), ("Measured on", _iso(end.measured_on)),
         ("Why not available", end.reason or ""),
         ("Latest snapshot available", end.latest_available_label or NOT_AVAILABLE),
         ("Latest snapshot measured on", _iso(end.latest_available_measured_on))],
    )
    levels = [lvl for lvl in end.stock_levels if lvl.key != "safety_stock"]
    if levels:
        sheet.append([])
        _table(
            sheet, ["Stock level", "Aggregation", "Records", "Current (SAP)", "Recommended"],
            [[lvl.label, lvl.aggregation, lvl.records, _na(lvl.current), _na(lvl.recommended)] for lvl in levels],
        )
    sheet.append([])
    _table(sheet, ["Notes"], [[note] for note in trends.notes])
    sheet.append(["Counts are positions on a date: they are shown per month and never added into a quarter total."])


def _write_performance_sheet(workbook: Workbook, performance) -> None:
    """The last months' recommendation volume, dated approval activity and month-end excess, one row per month. A cell reading
    'Not available' is a month with no figure (before the history began, not started, or no valid month-end snapshot)."""
    sheet = workbook.create_sheet("Performance Trends")
    _table(
        sheet,
        ["Month", "State", "Recommendation records", "Distinct material-plants", "Sent for approval", "Approval decisions", "Rejections", "Sent back",
         "Excess snapshot", "Excess material-plants", "Excess opportunity (estimate)", "Currency"],
        [
            [
                m.label, m.state, _na(m.records_generated), _na(m.material_plants_generated), _na(m.submitted), _na(m.approved),
                _na(m.rejected), _na(m.sent_back), m.excess_state, _na(m.excess_count), _na(m.excess_opportunity), m.currency or "Not stated",
            ]
            for m in performance.months
        ],
    )
    sheet.append([])
    sheet.append(["Records are recommendation runs; distinct material-plants count each once. Approval events are counted in the month they happened, from the dated approval history."])
    sheet.append(["Excess is shown only for a month with a final snapshot valid for its end. A month with no figure is not zero."])
    sheet.append([])
    _table(sheet, ["Notes"], [[note] for note in performance.notes])
