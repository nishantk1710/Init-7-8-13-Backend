"""The I07 Excel exports' column layouts and workbook: one formatted sheet, one row per recommendation.

Three exports share these columns, in the order the business asked for:

* **Stock item** (Recommendations page, Stock item view) -- :data:`STOCK_ITEM_COLUMNS`.
* **OAR to Stock item** (Recommendations page, OAR view) -- :data:`CONVERSION_COLUMNS`, which adds Conversion
  Eligibility and Confidence after the Recommendation Type.
* **Stock item to OAR** (its own tab, ``app/api/i7/reverse_conversion_excel.py``) -- :data:`CONVERSION_COLUMNS` too.

Quantities and money are written as real numbers (so Excel can sort, filter and sum them) -- a whole quantity without
a trailing decimal point -- and a missing value as the text ``null``, never 0. Every text cell is stored as text, so a
description or reason can never run as a formula. Value Change is the change in stock value: released capital is
negative, tied-up capital positive.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

SHEET_NAME = "Recommendations"

COUNTED_YES = "Yes"
"""The "Counted in Working Capital" cell of a row the Overview's Working Capital card includes. A row it leaves out
reads ``No - <reason>`` (see :func:`counted_label`), so the column can be filtered on "Yes" or "No"."""


def counted_label(counted: bool, why_not: str | None = None) -> str:
    """The cell for "Counted in Working Capital": ``Yes``, or ``No - <reason>``."""
    if counted:
        return COUNTED_YES
    return f"No - {why_not}" if why_not else "No"


# --- Column names --------------------------------------------------------------------------------------------------

MATERIAL = "Material Number"
DESCRIPTION = "Material Description"
PLANT = "Plant"
MRP_TYPE = "MRP Type"
CRITICALITY = "Criticality"
CONSUMPTION = "Consumption (12 Month)"
CONSUMPTION_MONTHS = (6, 12, 24)
"""The windows the export offers for the Consumption column; 12 is the page's own."""
CONSUMPTION_6 = "Consumption (6 Month)"
CONSUMPTION_24 = "Consumption (24 Month)"
_CONSUMPTION_BY_MONTHS = {6: CONSUMPTION_6, 12: CONSUMPTION, 24: CONSUMPTION_24}
CONSUMPTION_UNIT = "_consumption_unit"
"""Not a column: a row mapping may carry the SAP base unit of its Consumption figure under this key. The cell stays a
number (Excel can sort and sum it) and shows the unit through its number format, so ``104500`` reads ``104,500 KG``."""
RECOMMENDATION_TYPE = "Recommendation Type"
CONVERSION_ELIGIBILITY = "Conversion Eligibility"
CONFIDENCE = "Confidence"
CURRENT_ROP = "Current ROP (SAP)"
CURRENT_MAX = "Current Max Stock (SAP)"
RECOMMENDED_ROP = "Recommended ROP"
RECOMMENDED_MAX = "Recommended Max Stock"
UNIT_PRICE = "Unit Price"
CURRENCY = "Currency"
VALUE_CHANGE = "Value Change"
VALUE_CHANGE_TYPE = "Value Change Type"
REASON = "Reason"
COUNTED = "Counted in Working Capital"

_LEADING = (MATERIAL, DESCRIPTION, PLANT, MRP_TYPE, CRITICALITY, CONSUMPTION, RECOMMENDATION_TYPE)
_TRAILING = (
    CURRENT_ROP,
    CURRENT_MAX,
    RECOMMENDED_ROP,
    RECOMMENDED_MAX,
    UNIT_PRICE,
    CURRENCY,
    VALUE_CHANGE,
    VALUE_CHANGE_TYPE,
    REASON,
    COUNTED,
)

STOCK_ITEM_COLUMNS: tuple[str, ...] = _LEADING + _TRAILING
"""The Stock item export."""

CONVERSION_COLUMNS: tuple[str, ...] = _LEADING + (CONVERSION_ELIGIBILITY, CONFIDENCE) + _TRAILING
"""The conversion layout: the Stock item columns plus the conversion verdict. Shared with the Min-Max to OAR export, which has
no sizing method, so it does not carry the sizing columns."""

OAR_COLUMNS: tuple[str, ...] = CONVERSION_COLUMNS
"""The OAR to Stock item export (and an unfiltered one, which can hold both kinds): the conversion layout. It carries no sizing
columns; how a row was sized is on the review panel."""



# --- Cell values ---------------------------------------------------------------------------------------------------

TYPE_STOCK_ITEM = "Stock item"
TYPE_OAR_TO_STOCK_ITEM = "OAR to Stock item"
TYPE_STOCK_ITEM_TO_OAR = "Stock item to OAR"

RELEASE_VALUE = "Release value"
TIE_UP = "Tie up"
NO_CHANGE = "No change"

ELIGIBLE = "Eligible"
NOT_ELIGIBLE = "Not eligible"
NOT_KNOWN = "Not known yet"

_ELIGIBILITY_LABELS = {"ELIGIBLE": ELIGIBLE, "NOT_ELIGIBLE": NOT_ELIGIBLE}


def value_change_type(release: Decimal | None) -> str | None:
    """"Release value" when the change frees capital, "Tie up" when it ties more up, "No change" at zero, and nothing
    when there is no figure. ``release`` is the capital released (positive = released), as the list computes it."""
    if release is None:
        return None
    if release > 0:
        return RELEASE_VALUE
    if release < 0:
        return TIE_UP
    return NO_CHANGE


def value_change_cell(release: Decimal | None) -> Decimal | None:
    """The Value Change cell: the change in stock value, so capital RELEASED is negative (the value goes down) and
    capital tied up is positive -- ``unit price x (recommended ROP - current ROP)``. ``release`` is the list's figure
    (positive = released); the Value Change Type column says which way it went."""
    return None if release is None else -release


def eligibility_label(code: str | None) -> str:
    """``ELIGIBLE`` / ``NOT_ELIGIBLE`` as the page words them; anything else is not known yet."""
    return _ELIGIBILITY_LABELS.get((code or "").upper(), NOT_KNOWN)


def confidence_label(code: str | None) -> str | None:
    """``HIGH`` -> ``High``; nothing stays nothing."""
    return code.strip().capitalize() if code and code.strip() else None


def consumption_column(months: int = 12) -> str:
    """The header of the Consumption column for a window of ``months`` (6, 12 or 24)."""
    try:
        return _CONSUMPTION_BY_MONTHS[months]
    except KeyError:
        raise ValueError(f"consumption window must be one of {CONSUMPTION_MONTHS}, not {months}") from None


def with_consumption_window(columns: Sequence[str], months: int = 12) -> tuple[str, ...]:
    """``columns`` with the Consumption column named for a window of ``months``."""
    label = consumption_column(months)
    return tuple(label if name == CONSUMPTION else name for name in columns)


# --- Workbook ------------------------------------------------------------------------------------------------------

_QUANTITY_COLUMNS = frozenset({CONSUMPTION, CONSUMPTION_6, CONSUMPTION_24, CURRENT_ROP, CURRENT_MAX, RECOMMENDED_ROP, RECOMMENDED_MAX})
_MONEY_COLUMNS = frozenset({UNIT_PRICE, VALUE_CHANGE})
_WIDTHS = {
    MATERIAL: 18,
    DESCRIPTION: 38,
    PLANT: 9,
    MRP_TYPE: 10,
    CRITICALITY: 12,
    CONSUMPTION: 22,
    CONSUMPTION_6: 22,
    CONSUMPTION_24: 22,
    RECOMMENDATION_TYPE: 20,
    CONVERSION_ELIGIBILITY: 14,
    CONFIDENCE: 12,
    CURRENT_ROP: 14,
    CURRENT_MAX: 16,
    RECOMMENDED_ROP: 14,
    RECOMMENDED_MAX: 16,
    UNIT_PRICE: 14,
    CURRENCY: 10,
    VALUE_CHANGE: 16,
    VALUE_CHANGE_TYPE: 15,
    REASON: 80,
    COUNTED: 34,
}

_WHOLE_FORMAT = "#,##0"
"""A whole quantity. ``#,##0.###`` would show ``1`` as ``1.`` -- Excel keeps the decimal point with no digits after it."""
_FRACTION_FORMAT = "#,##0.###"
_MONEY_FORMAT = "#,##0.00"
EMPTY = "null"
"""What a cell with no value reads, so a missing figure is never mistaken for a blank the reader forgot to fill."""


def _quantity_format(value: Decimal | int | float, unit: str | None = None) -> str:
    base = _WHOLE_FORMAT if value == int(value) else _FRACTION_FORMAT
    # The unit is literal text in the number format; a quote or backslash would end or escape it.
    literal = re.sub(r'["\\;]', "", unit or "").strip()
    return f'{base} "{literal}"' if literal else base
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="1F3864")
_HEADER_BORDER = Border(bottom=Side(style="thin", color="808080"))
_EXCEL_CELL_LIMIT = 32767
# Characters XML (and so an .xlsx) cannot hold; openpyxl refuses a string that has one.
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _text(value: str | None) -> str | None:
    """Free text for a cell: control characters dropped, kept inside Excel's per-cell limit; empty is no value."""
    if value is None or value == "":
        return None
    return _ILLEGAL.sub("", value)[:_EXCEL_CELL_LIMIT]


def build_recommendations_workbook(
    rows: Iterable[Mapping[str, str | Decimal | int | None]],
    columns: Sequence[str] = STOCK_ITEM_COLUMNS,
    sheet_name: str = SHEET_NAME,
) -> BytesIO:
    """The workbook for ``rows`` -- each a mapping from column name to value; a column a row does not name is empty --
    laid out in ``columns`` order, as an in-memory ``BytesIO`` positioned at 0, ready to send as a response body."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    write_sheet(sheet, rows, columns)
    out = BytesIO()
    workbook.save(out)
    out.seek(0)
    return out


def write_sheet(
    sheet,
    rows: Iterable[Mapping[str, object]],
    columns: Sequence[str],
    *,
    quantity_columns: frozenset[str] = frozenset(),
    money_columns: frozenset[str] = frozenset(),
    wrap_columns: frozenset[str] = frozenset(),
) -> int:
    """Write ``rows`` into the empty ``sheet`` in the export layout (styled header, number formats, "null" for a missing
    value, text kept as text, frozen header, filter arrows). Returns the number of rows written. ``quantity_columns`` /
    ``money_columns`` / ``wrap_columns`` name further columns formatted like the export's own."""
    quantities = _QUANTITY_COLUMNS | quantity_columns
    money = _MONEY_COLUMNS | money_columns
    wrapped = [columns.index(name) + 1 for name in (REASON, *sorted(wrap_columns)) if name in columns]
    sheet.append(list(columns))

    count = 0
    for row in rows:
        values = [row.get(column) for column in columns]
        values = [_text(value) if isinstance(value, str) else value for value in values]
        # A cell with no value says so ("null") rather than being left blank.
        values = [EMPTY if value is None else value for value in values]
        sheet.append(values)
        count += 1
        excel_row = sheet.max_row
        for index, (name, value) in enumerate(zip(columns, values), start=1):
            cell = sheet.cell(row=excel_row, column=index)
            if isinstance(value, str):
                # A text cell is always text: openpyxl would turn a leading "=" into a formula.
                cell.data_type = "s"
            elif name in quantities:
                cell.number_format = _quantity_format(value, row.get(CONSUMPTION_UNIT) if name in _CONSUMPTION_BY_MONTHS.values() else None)
            elif name in money:
                cell.number_format = _MONEY_FORMAT
        for column in wrapped:
            sheet.cell(row=excel_row, column=column).alignment = Alignment(wrap_text=True, vertical="top")

    for cell in sheet[1]:
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.border = _HEADER_BORDER
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 32
    for index, name in enumerate(columns, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = _WIDTHS.get(name, 60 if name in wrap_columns else 16)
    sheet.freeze_panes = "A2"
    # The filter arrows on the header row, covering the data (just the header when there are no rows).
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{max(count + 1, 2)}"
    return count
