"""The pending criticality changes, as a workbook the inventory team works through in SAP.

One row per material-plant whose reviewer decided it is not a production stopper (an active ``NORMAL`` decision). The row stays
until the material's criticality in ZMM065 changes (the next pipeline run then supersedes the decision) or its history tier changes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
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

COLUMNS: tuple[str, ...] = (MATERIAL, DESCRIPTION, PLANT, CURRENT, RECOMMENDED, DECIDED_BY, DECIDED_AT, COMMENT, HISTORY, WINDOW, ISSUES)
SHEET_NAME = "Criticality changes"


def build_workbook(rows: Iterable[Mapping[str, object]]) -> BytesIO:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_NAME
    write_sheet(sheet, rows, COLUMNS, wrap_columns=frozenset({COMMENT}))
    out = BytesIO()
    workbook.save(out)
    out.seek(0)
    return out
