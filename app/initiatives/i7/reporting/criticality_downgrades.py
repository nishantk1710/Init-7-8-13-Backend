"""The pending criticality changes, as a workbook the inventory team works through in SAP.

One row per material-plant whose reviewer decided it is not a production stopper (an active ``NORMAL`` decision). The row stays
until the material's criticality in ZMM065 changes (the next pipeline run then supersedes the decision) or its history tier changes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from io import BytesIO

from openpyxl import Workbook

from app.initiatives.i7.reporting.recommendations_export import write_sheet

MATERIAL = "Material Number"
DESCRIPTION = "Material Description"
PLANT = "Plant"
CURRENT = "Current Criticality (ZMM065)"
RECOMMENDED = "Recommended Criticality"
DECIDED_BY = "Decided By"
DECIDED_AT = "Decided At"
COMMENT = "Reviewer's Comment"
HISTORY = "History Tier"
WINDOW = "Months of History Read"
ISSUES = "Issues in that Window"
AS_OF = "As of (last pipeline run)"

COLUMNS: tuple[str, ...] = (
    MATERIAL, DESCRIPTION, PLANT, CURRENT, RECOMMENDED, DECIDED_BY, DECIDED_AT, COMMENT, HISTORY, WINDOW, ISSUES, AS_OF,
)
SHEET_NAME = "Criticality changes"
ABOUT_SHEET = "About this list"
NOT_LIVE = (
    "This list is what the last pipeline run saw, not live SAP. A criticality changed in SAP since then still appears here until "
    "the next run notices it. Check the material in SAP before changing it."
)


def build_workbook(rows: Iterable[Mapping[str, object]], as_of: datetime | None = None) -> BytesIO:
    """The workbook: the pending changes, each row carrying the as-of date, and a second sheet that says what the list is."""
    stamp = as_of.strftime("%Y-%m-%d %H:%M UTC") if as_of is not None else "not known"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_NAME
    write_sheet(sheet, ({**row, AS_OF: stamp} for row in rows), COLUMNS, wrap_columns=frozenset({COMMENT}))
    about = workbook.create_sheet(ABOUT_SHEET)
    about.append(["As of (last pipeline run)", stamp])
    about.append(["Note", NOT_LIVE])
    about.column_dimensions["A"].width = 28
    about.column_dimensions["B"].width = 110
    out = BytesIO()
    workbook.save(out)
    out.seek(0)
    return out
