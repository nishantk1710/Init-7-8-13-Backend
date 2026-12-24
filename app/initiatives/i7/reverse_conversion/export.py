"""CSV export of the Min-Max -> OAR recommendation.

UTF-8 with a byte-order mark (so Excel reads it as UTF-8), CRLF line ends, one header row, and the
calculation anchor and policy version on every row -- a file on its own says how it was produced.

FORMULA INJECTION. A spreadsheet runs a cell that starts with ``=``, ``+``, ``-`` or ``@`` (or a tab or
carriage return) as a formula. A material description is free text from SAP, so every text cell that
starts with one of those characters gets a leading apostrophe, which a spreadsheet shows as plain text.
Numbers are written as numbers and are never altered.

CURRENCY. ``stock_value`` is in ZAR by the rule the OAR and Stock item figures use (a price in ZAR as it is, in
NAD at 1:1; any other or no currency is left out, so the value is empty). ``currency`` says ``ZAR`` when a price is
counted, and ``price_currency`` is what SAP stated.
"""

import csv
import io
from collections.abc import Iterable, Mapping
from decimal import Decimal

from app.initiatives.i7.policy.reverse_conversion import ReverseConversionPolicy
from app.initiatives.i7.reporting import recommendations_export as layout
from app.initiatives.i7.reverse_conversion.service import RecommendationRow
from app.initiatives.i7.reverse_conversion.types import AnchorResolution, ReverseCategory

BOM = "﻿"
_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

COLUMNS = (
    "material",
    "description",
    "plant",
    "mrp_type",
    "criticality",
    "category",
    "oar_conversion",
    "reason",
    "confidence",
    "explanation",
    "decision_rule",
    "issues_latest_12m",
    "months_with_consumption_12m",
    "issues_prior_12m",
    "first_valid_movement_month",
    "last_valid_movement_month",
    "months_since_last_movement",
    "history_span_months",
    "lifetime_months_with_use",
    "lead_time_days",
    "lead_time_bucket",
    "current_stock",
    "minbe",
    "mabst",
    "unit_price",
    "stock_value",
    "currency",
    "price_currency",
    "anchor_month",
    "policy_version",
)


def csv_safe(value: str | None) -> str:
    """A text cell that a spreadsheet cannot run as a formula."""
    if value is None:
        return ""
    return "'" + value if value.startswith(_DANGEROUS_PREFIXES) else value


def _month(value) -> str:
    return f"{value:%Y-%m}" if value is not None else ""


def _number(value: Decimal | int | float | None) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        # No exponent, no trailing zeros: 1500.000 -> 1500, 12.5000 -> 12.5.
        return format(value.normalize(), "f")
    return str(value)


def _row(row: RecommendationRow, anchor: AnchorResolution, policy: ReverseConversionPolicy) -> list[str]:
    m = row.metrics
    return [
        csv_safe(row.material),
        csv_safe(row.description),
        csv_safe(row.plant),
        csv_safe(row.mrp_type),
        csv_safe(row.criticality),
        row.category.value,
        "Eligible" if row.category is ReverseCategory.RECOMMENDED_FOR_OAR else "Not eligible",
        row.reason.value,
        row.confidence.value if row.confidence else "",
        csv_safe(row.detail),
        str(row.rule),
        str(m.issues_latest_window),
        str(m.months_with_use_latest_window),
        str(m.issues_prior_window),
        _month(m.first_valid_month),
        _month(m.last_valid_month),
        _number(m.months_since_last_movement),
        _number(m.history_span_months),
        str(m.lifetime_months_with_use),
        _number(row.lead_time_days),
        row.lead_time_bucket,
        _number(row.current_stock),
        _number(row.minbe),
        _number(row.mabst),
        _number(row.unit_price),
        _number(row.stock_value),
        row.value_currency or "",
        row.price_currency or "",
        _month(anchor.month),
        policy.policy_version,
    ]


def rows_to_csv(rows: Iterable[RecommendationRow], anchor: AnchorResolution, policy: ReverseConversionPolicy) -> bytes:
    """The recommendations as one UTF-8 CSV document (with BOM)."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow(_row(row, anchor, policy))
    return (BOM + buffer.getvalue()).encode("utf-8")


# --- Excel ---------------------------------------------------------------------------------------------------------
#
# The Stock item to OAR tab's "Export Excel", in the column order every I07 export shares
# (``app/initiatives/i7/reporting/recommendations_export.CONVERSION_COLUMNS``): numbers are numbers (Excel can sort,
# filter and sum them), a missing value reads "null", and every text cell is stored as text, so a description can
# never run as a formula (no apostrophe is needed there).
#
# Converting to OAR means ordering only when needed, so an Eligible row's recommended reorder point and max stock are
# 0 and it releases unit price x the current reorder point (MINBE) -- the Working Capital formula with the recommended
# reorder point set to 0, as the Overview's Stock item to OAR figures count it. The Value Change cell is the change in
# stock value, so that release is NEGATIVE, and Value Change Type reads "Release value". A Not eligible row stays on
# Min-Max: nothing is recommended, so those cells read "null" and its Value Change Type says "No change". "Counted in Working Capital" is worked out by the caller, who owns the recommendations and prices.

EXCEL_SHEET = "Stock item to OAR"
EXCEL_COLUMNS: tuple[str, ...] = layout.CONVERSION_COLUMNS
COUNTED_COLUMN = layout.COUNTED


def _reason(row: RecommendationRow) -> str:
    """The Reason as the page shows it: the reason's name, then its explanation -- the labelled lines when there are
    any, otherwise the one paragraph."""
    if row.points:
        return "\n".join([row.reason.value, *(f"{label}: {text}" for label, text in row.points)])
    return f"{row.reason.value}: {row.detail}" if row.detail else row.reason.value


def _release(row: RecommendationRow) -> Decimal | None:
    """Unit price x MINBE: the capital converting to OAR releases. None without a price or a reorder point."""
    if row.unit_price is None or row.minbe is None:
        return None
    return row.unit_price * row.minbe


def excel_row(
    row: RecommendationRow, counted: str, consumption: Decimal | None = None, consumption_unit: str | None = None,
    consumption_months: int = 12,
) -> dict[str, object]:
    """One Excel row, keyed by column name. ``consumption`` is the units used in the rule's latest 12 months (None when
    it could not be read, which the sheet shows as "null")."""
    eligible = row.category is ReverseCategory.RECOMMENDED_FOR_OAR
    value_change = _release(row) if eligible else None
    return {
        layout.MATERIAL: row.material,
        layout.DESCRIPTION: row.description,
        layout.PLANT: row.plant,
        layout.MRP_TYPE: row.mrp_type,
        layout.CRITICALITY: row.criticality,
        layout.consumption_column(consumption_months): consumption,
        layout.CONSUMPTION_UNIT: consumption_unit,
        layout.RECOMMENDATION_TYPE: layout.TYPE_STOCK_ITEM_TO_OAR,
        layout.CONVERSION_ELIGIBILITY: layout.ELIGIBLE if eligible else layout.NOT_ELIGIBLE,
        layout.CONFIDENCE: row.confidence.value if row.confidence else None,
        layout.CURRENT_ROP: row.minbe,
        layout.CURRENT_MAX: row.mabst,
        layout.RECOMMENDED_ROP: Decimal(0) if eligible else None,
        layout.RECOMMENDED_MAX: Decimal(0) if eligible else None,
        layout.UNIT_PRICE: row.unit_price,
        layout.CURRENCY: row.price_currency,
        # value_change is the release (positive); the cell shows the change in stock value, so a release is negative.
        layout.VALUE_CHANGE: layout.value_change_cell(value_change),
        layout.VALUE_CHANGE_TYPE: layout.value_change_type(value_change) if eligible else layout.NO_CHANGE,
        layout.REASON: _reason(row),
        layout.COUNTED: counted,
    }


def rows_to_xlsx(
    rows: Iterable[RecommendationRow],
    anchor: AnchorResolution,
    policy: ReverseConversionPolicy,
    counted: Mapping[tuple[str, str], str],
    consumption: Mapping[tuple[str, str], Decimal] | None = None,
    consumption_units: Mapping[tuple[str, str], str | None] | None = None,
    consumption_months: int = 12,
) -> io.BytesIO:
    """The recommendations as one Excel workbook, positioned at 0.

    ``counted`` says, for each ``(material, plant)``, what the "Counted in Working Capital" cell reads. A row it does
    not name reads "No". The calculation month and policy version travel as the response's headers, not as columns."""
    return layout.build_recommendations_workbook(
        (
            excel_row(
                row,
                counted.get((row.material, row.plant), "No"),
                (consumption or {}).get((row.material, row.plant)),
                (consumption_units or {}).get((row.material, row.plant)),
                consumption_months,
            )
            for row in rows
        ),
        layout.with_consumption_window(EXCEL_COLUMNS, consumption_months),
        EXCEL_SHEET,
    )
