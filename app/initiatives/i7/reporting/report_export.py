"""I07 Quarterly Report -- Excel export (``GET /reports/quarterly/{quarter}/export``).

The workbook a reader downloads from the quarterly report page. Seven sheets:

* ``Metadata`` -- the report's quarter and period, then every count the report page shows: the KPI cards, each chart's
  figures, the OAR to Stock item / Stock item to OAR eligibility counts, and the SAP adoption counts for each of the
  three recommendation types.
* ``Rec - Stock item``, ``Rec - OAR to Stock item``, ``Rec - Stock item to OAR`` -- every recommendation of the quarter
  with SAP's current and the recommended values, in exactly the columns of the Recommendations page's own Excel export
  for that type (``recommendations_export``).
* ``Adoption - Stock item``, ``Adoption - OAR to Stock item``, ``Adoption - Stock item to OAR`` -- every material of the
  quarter the Adoption Tracking page tracks, as that page shows it: what was recommended, what SAP holds now (adopted),
  and the Value change of each.

**Which materials.** The quarter's own: the newest recommendation of each material-plant generated in the period, plus
those carried forward into it (``kpi_definitions.newest_in_period_ids``) -- the population the report's figures count.
Stock item to OAR comes from the Min-Max -> OAR run in force at the quarter's end (``snapshot.run_in_force_at``) and
the conversion requests raised from it.

**Final reports.** Once a report is final its population is saved with it (``frozen_materials``); the Stock item and
OAR to Stock item sheets then list exactly those saved rows and take Adopted by Quarter End from the saved flag, so
nothing after the quarter's end can add, drop or re-mark a row. Stock item to OAR already comes from the run in force
at the quarter's end.

**When.** The figures on the Metadata sheet's report sections are the saved report's (what the page shows). The
material sheets are read when the file is downloaded: the adoption status is today's, and the ``Adopted by Quarter
End`` column says whether SAP had adopted it by the quarter's last day (the rule the report's adopted list uses).

**Value change** is the change in stock value, as in the Recommendations page's export: a minus is capital released,
a plus is capital tied up. A value that cannot be worked out reads ``null``, never 0.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

from app.initiatives.i7.reporting import recommendations_export as layout
from app.schemas.i7.reports import QuarterlyReport

_HEADER_FONT = Font(bold=True)
_SECTION_FONT = Font(bold=True, size=12)

NOT_AVAILABLE = "Not available"

#: The sheets, in order. Excel caps a sheet name at 31 characters.
REC_SHEETS = {
    layout.TYPE_STOCK_ITEM: "Rec - Stock item",
    layout.TYPE_OAR_TO_STOCK_ITEM: "Rec - OAR to Stock item",
    layout.TYPE_STOCK_ITEM_TO_OAR: "Rec - Stock item to OAR",
}
ADOPTION_SHEETS = {
    layout.TYPE_STOCK_ITEM: "Adoption - Stock item",
    layout.TYPE_OAR_TO_STOCK_ITEM: "Adoption - OAR to Stock item",
    layout.TYPE_STOCK_ITEM_TO_OAR: "Adoption - Stock item to OAR",
}
TYPES = (layout.TYPE_STOCK_ITEM, layout.TYPE_OAR_TO_STOCK_ITEM, layout.TYPE_STOCK_ITEM_TO_OAR)


# --- Shared helpers ---------------------------------------------------------------------------------


def _na(value):
    """A figure, or the words "Not available" -- never a blank or a 0 standing in for a missing value."""
    return NOT_AVAILABLE if value is None else value


def _iso(value):
    return NOT_AVAILABLE if value is None else value.isoformat()


def _section(sheet: Worksheet, title: str, note: str | None = None) -> None:
    """A blank line (unless the sheet is empty), the section's title in bold, and an optional note under it."""
    if sheet.max_row > 1 or sheet.cell(1, 1).value is not None:
        sheet.append([])
    sheet.append([title])
    sheet.cell(sheet.max_row, 1).font = _SECTION_FONT
    if note:
        sheet.append([note])


def _table(sheet: Worksheet, headers: list[str], rows: Iterable[list]) -> None:
    sheet.append(headers)
    for cell in sheet[sheet.max_row]:
        cell.font = _HEADER_FONT
    for row in rows:
        sheet.append(row)


def _facts(sheet: Worksheet, facts: list[tuple[str, object]]) -> None:
    _table(sheet, ["Field", "Value"], [[label, value] for label, value in facts])


def _autosize(sheet: Worksheet) -> None:
    """Column widths that fit the content (capped)."""
    widths: dict[str, int] = {}
    for row in sheet.iter_rows():
        for cell in row:
            if cell.value is not None:
                widths[cell.column_letter] = max(widths.get(cell.column_letter, 0), min(len(str(cell.value)), 60))
    for letter, width in widths.items():
        sheet.column_dimensions[letter].width = max(width + 2, 10)


# --- The report page's KPI cards ---------------------------------------------------------------------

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


# --- Adoption sheet layout ---------------------------------------------------------------------------

STATUS = "Adoption Status"
STAGE = "Stage"
ADOPTED_BY_END = "Adopted by Quarter End"
HANDED_ON = "Handed to SAP on"
WINDOW_ENDS = "Tracking Window Ends"
ADOPTED_ON = "Adopted on"
CHECKED = "What Was Checked"
DETAIL = "Detail"
BEFORE_ROP = "SAP Before: ROP"
BEFORE_MAX = "SAP Before: Max Stock"
REC_ROP = "Recommended ROP"
REC_MAX = "Recommended Max Stock"
REC_VC_ROP = "Recommended Value Change: ROP"
REC_VC_MAX = "Recommended Value Change: Max Stock"
NOW_ROP = "Adopted (SAP Now): ROP"
NOW_MAX = "Adopted (SAP Now): Max Stock"
NOW_VC_ROP = "Adopted Value Change: ROP"
NOW_VC_MAX = "Adopted Value Change: Max Stock"
MRP_BEFORE = "MRP Type: SAP Before"
MRP_APPROVED = "MRP Type: Approved"
MRP_NOW = "MRP Type: SAP Now"

ADOPTION_COLUMNS: tuple[str, ...] = (
    layout.MATERIAL, layout.DESCRIPTION, layout.PLANT, layout.RECOMMENDATION_TYPE,
    STATUS, STAGE, ADOPTED_BY_END, HANDED_ON, WINDOW_ENDS, ADOPTED_ON, CHECKED,
    BEFORE_ROP, BEFORE_MAX, REC_ROP, REC_MAX, REC_VC_ROP, REC_VC_MAX,
    NOW_ROP, NOW_MAX, NOW_VC_ROP, NOW_VC_MAX,
    MRP_BEFORE, MRP_APPROVED, MRP_NOW, layout.UNIT_PRICE, layout.CURRENCY, DETAIL,
)
_ADOPTION_QUANTITIES = frozenset({BEFORE_ROP, BEFORE_MAX, REC_ROP, REC_MAX, NOW_ROP, NOW_MAX})
_ADOPTION_MONEY = frozenset({REC_VC_ROP, REC_VC_MAX, NOW_VC_ROP, NOW_VC_MAX})

#: The Adoption Tracking page's status words (``adoptionPageStatus`` in the frontend).
_PAGE_STATUS = {"ADOPTED": "Adopted", "PARTIALLY_ADOPTED": "Partially adopted", "NOT_ADOPTED": "Not adopted"}
PENDING = "Pending"
UNKNOWN = "Unknown"
HANDED = "Handed to SAP"
NOT_HANDED = "Not yet handed to SAP"


def page_status(status: str, pending: bool) -> str:
    return _PAGE_STATUS.get(status, PENDING if pending else UNKNOWN)


def _decimal(text: str | None) -> Decimal | None:
    if text is None or str(text).strip() == "":
        return None
    try:
        return Decimal(str(text).strip().replace(",", ""))
    except InvalidOperation:
        return None


def _field(item, key: str):
    return next((f for f in item.fields if f.key == key), None)


def _cell_vc(release: Decimal | None) -> Decimal | None:
    """An adoption Value change (positive = released) as the export writes it (released = minus)."""
    return layout.value_change_cell(release)


def adoption_row(item, *, adopted_by_end: bool, conversion: dict | None = None) -> dict[str, object]:
    """One Adoption sheet row from an Adoption Tracking list item. ``conversion`` (Stock item to OAR only): the run's
    ``unit_price``, ``currency`` and ``release`` (unit price x current reorder point, the capital converting releases)."""
    values = item.values
    row: dict[str, object] = {
        layout.MATERIAL: item.sap_material_number,
        layout.DESCRIPTION: item.description,
        layout.PLANT: item.sap_plant_code,
        layout.RECOMMENDATION_TYPE: {
            "STOCK_ITEM": layout.TYPE_STOCK_ITEM, "OAR_TO_STOCK": layout.TYPE_OAR_TO_STOCK_ITEM,
            "STOCK_TO_OAR": layout.TYPE_STOCK_ITEM_TO_OAR,
        }.get(item.recommendation_type, item.recommendation_type),
        STATUS: page_status(item.status, item.pending),
        STAGE: HANDED if item.approved_on is not None else NOT_HANDED,
        ADOPTED_BY_END: "Yes" if adopted_by_end else "No",
        HANDED_ON: item.approved_on.isoformat() if item.approved_on else None,
        WINDOW_ENDS: item.window_ends_on.isoformat() if item.window_ends_on else None,
        ADOPTED_ON: item.adopted_on.isoformat() if item.adopted_on else None,
        CHECKED: item.check_type or None,
        DETAIL: item.detail,
    }
    mrp = _field(item, "mrp_type")
    if mrp is not None:
        row[MRP_BEFORE], row[MRP_APPROVED], row[MRP_NOW] = mrp.before, mrp.expected, mrp.now
    if values is not None:
        row.update({
            BEFORE_ROP: values.before.rop, BEFORE_MAX: values.before.max_stock,
            REC_ROP: values.approved.rop, REC_MAX: values.approved.max_stock,
            REC_VC_ROP: _cell_vc(values.approved.rop_value_change), REC_VC_MAX: _cell_vc(values.approved.max_stock_value_change),
            layout.UNIT_PRICE: values.unit_price, layout.CURRENCY: values.currency,
        })
        if values.sap_now is not None:
            row.update({
                NOW_ROP: values.sap_now.rop, NOW_MAX: values.sap_now.max_stock,
                NOW_VC_ROP: _cell_vc(values.sap_now.rop_value_change),
                NOW_VC_MAX: _cell_vc(values.sap_now.max_stock_value_change),
            })
        return row
    # Stock item to OAR: no stored value set. The reorder point / max stock come from the check's own fields; converting
    # to OAR takes the reorder point to 0, so it releases unit price x SAP's reorder point (the Working Capital rule).
    for key, before, approved, now in (("reorder_point", BEFORE_ROP, REC_ROP, NOW_ROP), ("maximum_stock", BEFORE_MAX, REC_MAX, NOW_MAX)):
        found = _field(item, key)
        if found is not None:
            row[before], row[approved], row[now] = _decimal(found.before), _decimal(found.expected), _decimal(found.now)
    if conversion is not None:
        release = conversion.get("release")
        row[layout.UNIT_PRICE] = conversion.get("unit_price")
        row[layout.CURRENCY] = conversion.get("currency")
        row[REC_VC_ROP] = _cell_vc(release)
        if item.status == "ADOPTED":
            row[NOW_VC_ROP] = _cell_vc(release)
        elif item.status == "NOT_ADOPTED":
            row[NOW_VC_ROP] = Decimal(0)  # SAP kept the stock item: nothing released
    return row


# --- What the quarter's material sheets hold ---------------------------------------------------------


@dataclass
class QuarterMaterials:
    """The rows of the six material sheets, by recommendation type, plus what the Metadata sheet says about them."""

    recommendations: dict[str, list[dict]] = field(default_factory=dict)
    adoption: dict[str, list[dict]] = field(default_factory=dict)
    stock_to_oar_note: str | None = None
    """Why the Stock item to OAR sheets are empty, when they are."""
    read_at: datetime | None = None
    frozen: bool = False
    """True when the Stock item / OAR to Stock item sheets list the rows saved with the final report."""


def collect_quarter_materials(
    session, period_start: date, period_end: date, quarter: str | None = None
) -> QuarterMaterials:
    """The material sheets' rows. For a final report whose material lists were saved with it
    (``frozen_materials.is_frozen``) the Stock item and OAR to Stock item sheets list exactly the saved
    recommendations, and Adopted by Quarter End is the saved flag -- so an approval, a rebuild or an SAP adoption
    after the quarter closed cannot add, drop or re-mark a row. Otherwise the quarter's population is read live."""
    from sqlalchemy import or_, select

    from app.api.i7.adoption import adoption_items, stock_to_oar_adoption_items
    from app.api.i7.recommendations import _apply_filters, _not_smooth, export_rows_for
    from app.api.i7.reverse_conversion_excel import counted_labels
    from app.initiatives.i7.reporting import frozen_materials, frozen_reverse, kpi_definitions
    from app.initiatives.i7.reverse_conversion import export as reverse_export
    from app.initiatives.i7.reverse_conversion.types import ReverseCategory
    from app.models.i7_recommendation import Recommendation
    from app.models.i7_reporting import QuarterlyReportMaterial as saved
    from app.models.i7_reverse import ReverseRun

    exclusive_end = period_end + timedelta(days=1)
    newest_first = (Recommendation.generated_at.desc(), Recommendation.id.desc())

    frozen = quarter is not None and frozen_materials.is_frozen(session, quarter)

    def period(statement):
        if not frozen:
            return kpi_definitions._newest_in_period(statement, period_start, exclusive_end)
        # The saved population; the sheets' own filters (type, has a recommended value, actionable) are properties
        # of the recommendation row itself, so they still apply to it as they did at the quarter's end.
        return statement.where(
            Recommendation.id.in_(select(saved.recommendation_row_id).where(saved.quarter == quarter))
        )

    def filtered(columns, **chosen):
        base = dict(
            status=None, plant=None, material=None, demand_class=None, is_oar=None, confidence=None, criticality=None,
            generated_from=None, generated_to=None,
        )
        base.update(chosen)
        return _apply_filters(select(columns), **base)

    out = QuarterMaterials(read_at=datetime.now(timezone.utc), frozen=frozen)

    # Recommendations: the Recommendations page's own export, over the quarter, for each type.
    for type_label, demand_type in ((layout.TYPE_STOCK_ITEM, "stock_item"), (layout.TYPE_OAR_TO_STOCK_ITEM, "oar")):
        ids = list(session.execute(
            period(filtered(Recommendation.id, demand_type=demand_type, has_recommended=True).where(_not_smooth())).order_by(*newest_first)
        ).scalars())
        out.recommendations[type_label] = list(export_rows_for(session, ids))

    # Adoption: the Adoption Tracking page's rows (something to adopt), over the quarter. Its Stock item toggle is every
    # actionable row that is not OAR, its OAR to Stock item toggle every OAR one.
    for type_label, condition in (
        (layout.TYPE_STOCK_ITEM, or_(~Recommendation.is_oar, Recommendation.is_oar.is_(None))),
        (layout.TYPE_OAR_TO_STOCK_ITEM, Recommendation.is_oar),
    ):
        rows = list(session.execute(
            period(filtered(Recommendation, actionable=True)).where(condition).order_by(*newest_first)
        ).scalars())
        if frozen:
            saved_adopted = set(session.execute(
                select(saved.recommendation_row_id).where(saved.quarter == quarter, saved.adopted_by_period_end)
            ).scalars())
            adopted_by_end = {row.recommendation_id for row in rows if row.id in saved_adopted}
        else:
            by_end = frozen_materials.adoption_by_period_end(session, rows, exclusive_end)
            adopted_by_end = {row.recommendation_id for row in rows if row.id in by_end}
        out.adoption[type_label] = [
            adoption_row(item, adopted_by_end=item.recommendation_id in adopted_by_end)
            for item in adoption_items(session, rows)
        ]

    # Stock item to OAR: a final report's saved rows (frozen_reverse), else the Min-Max -> OAR run in force at the
    # quarter's end (or, when its rows have been pruned, the newest run that still has them).
    adoption_run = None
    if quarter is not None and frozen_reverse.is_frozen(session, quarter):
        saved_reverse = frozen_reverse.load_saved(session, quarter)
        recommendations, conversions = saved_reverse.rows, saved_reverse.conversions
        if saved_reverse.fallback:
            out.stock_to_oar_note = frozen_reverse.FALLBACK_NOTE
        if saved_reverse.run_id is not None:
            adoption_run = session.get(ReverseRun, saved_reverse.run_id)
        convert_keys = saved_reverse.convert_keys
    else:
        run, report, fallback = frozen_reverse.pick_run(session, exclusive_end)
        recommendations, conversions, convert_keys = [], {}, None
        if report is not None:
            counted = counted_labels(session, report.rows)
            recommendations = [
                reverse_export.excel_row(row, counted.get((row.material, row.plant), "No")) for row in report.rows
            ]
            conversions = {
                (row.material, row.plant): {
                    "unit_price": row.unit_price,
                    "currency": row.price_currency,
                    "release": (
                        row.unit_price * row.minbe
                        if row.category is ReverseCategory.RECOMMENDED_FOR_OAR and row.unit_price is not None and row.minbe is not None
                        else None
                    ),
                }
                for row in report.rows
            }
            adoption_run = run
            if fallback:
                out.stock_to_oar_note = frozen_reverse.FALLBACK_NOTE
    out.recommendations[layout.TYPE_STOCK_ITEM_TO_OAR] = recommendations
    if not recommendations:
        out.adoption[layout.TYPE_STOCK_ITEM_TO_OAR] = []
        out.stock_to_oar_note = (
            "No Min-Max to OAR run is on record for this quarter (none had run by its end, or it has since been "
            "replaced by newer runs), so the Stock item to OAR sheets are empty."
        )
        return out
    items, _ = stock_to_oar_adoption_items(session, run=adoption_run, candidates=convert_keys)
    out.adoption[layout.TYPE_STOCK_ITEM_TO_OAR] = [
        adoption_row(
            item,
            adopted_by_end=item.status == "ADOPTED" and item.adopted_on is not None and item.adopted_on < exclusive_end,
            conversion=conversions.get((item.sap_material_number, item.sap_plant_code)),
        )
        for item in items
    ]
    return out


# --- The workbook --------------------------------------------------------------------------------------


def build_quarterly_report_workbook(report: QuarterlyReport, session=None) -> BytesIO:
    """The quarterly report's Excel export, as an in-memory ``BytesIO`` positioned at 0.

    Without a ``session`` (an offline preview) only the Metadata sheet is written: the material sheets are read from
    the database."""
    workbook = Workbook()
    meta = workbook.active
    meta.title = "Metadata"

    materials = None
    if session is not None:
        materials = collect_quarter_materials(
            session, report.metadata.period_start, report.metadata.period_end, report.metadata.quarter
        )

    _write_metadata(meta, report, materials)
    _autosize(meta)

    if materials is not None:
        for type_label in TYPES:
            columns = layout.STOCK_ITEM_COLUMNS if type_label == layout.TYPE_STOCK_ITEM else layout.CONVERSION_COLUMNS
            layout.write_sheet(workbook.create_sheet(REC_SHEETS[type_label]), materials.recommendations[type_label], columns)
        for type_label in TYPES:
            layout.write_sheet(
                workbook.create_sheet(ADOPTION_SHEETS[type_label]), materials.adoption[type_label], ADOPTION_COLUMNS,
                quantity_columns=_ADOPTION_QUANTITIES, money_columns=_ADOPTION_MONEY, wrap_columns=frozenset({DETAIL}),
            )

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


# --- The Metadata sheet --------------------------------------------------------------------------------


def _tally(rows: list[dict], column: str) -> Counter:
    return Counter(row.get(column) for row in rows)


def _write_metadata(sheet: Worksheet, report: QuarterlyReport, materials: QuarterMaterials | None) -> None:
    metadata = report.metadata
    _facts(
        sheet,
        [
            ("Quarter", metadata.quarter),
            ("Period Start", metadata.period_start.isoformat()),
            ("Period End", metadata.period_end.isoformat()),
            ("Generated At", metadata.generated_at.isoformat()),
        ],
    )

    if materials is not None:
        _write_material_counts(sheet, materials)

    management = report.management
    if management is None:
        _section(sheet, "Report figures", "Not in this report: it was saved before the report page's cards and charts existed.")
    else:
        _write_cards_and_charts(sheet, management)

    _section(sheet, "How to read this workbook")
    for line in (
        "Value change is the change in stock value: a minus is capital released, a plus is capital tied up. 'null' or "
        "'Not available' means it could not be worked out; it is never a 0.",
        "The Rec sheets list every recommendation of the quarter (the newest of each material-plant, and those carried "
        "into it) in the Recommendations page's own Excel columns for that type.",
        "The Adoption sheets list every material of the quarter the Adoption Tracking page tracks. Adoption Status is "
        "as checked when this file was downloaded; Adopted by Quarter End says whether SAP had adopted it by the "
        "quarter's last day.",
        "Pending: handed to SAP with no SAP result yet, or not yet handed to SAP (the Stage column says which).",
        "The card and chart figures are the saved report's, as the report page shows them.",
    ):
        sheet.append([line])
    if materials is not None and materials.frozen:
        sheet.append([
            "This report is final: the Stock item and OAR to Stock item sheets list the recommendations saved with it "
            "at the quarter's end, and Adopted by Quarter End is as saved then. Later approvals, rebuilds and SAP "
            "adoptions do not change which rows are listed."
        ])
    if materials is not None and materials.read_at is not None:
        sheet.append([f"Material sheets read at {materials.read_at.isoformat(timespec='seconds')}."])


def _write_material_counts(sheet: Worksheet, materials: QuarterMaterials) -> None:
    # --- Recommendations, by type -------------------------------------------------------------------
    _section(sheet, "Recommendations in the quarter", "Counted over the Rec sheets of this workbook.")
    rows = []
    for type_label in TYPES:
        recs = materials.recommendations.get(type_label, [])
        change = _tally(recs, layout.VALUE_CHANGE_TYPE)
        counted = sum(1 for r in recs if r.get(layout.COUNTED) == layout.COUNTED_YES)
        rows.append([
            type_label, len(recs), change.get(layout.RELEASE_VALUE, 0), change.get(layout.TIE_UP, 0),
            change.get(layout.NO_CHANGE, 0), counted,
        ])
    _table(sheet, ["Recommendation type", "Recommendations", "Release value", "Tie up", "No change",
                   "Counted in Working Capital"], rows)

    # --- Eligibility --------------------------------------------------------------------------------
    _section(sheet, "Conversion eligibility")
    rows = []
    for type_label in (layout.TYPE_OAR_TO_STOCK_ITEM, layout.TYPE_STOCK_ITEM_TO_OAR):
        recs = materials.recommendations.get(type_label, [])
        eligibility = _tally(recs, layout.CONVERSION_ELIGIBILITY)
        rows.append([
            type_label, eligibility.get(layout.ELIGIBLE, 0), eligibility.get(layout.NOT_ELIGIBLE, 0),
            eligibility.get(layout.NOT_KNOWN, 0), len(recs),
        ])
    _table(sheet, ["Recommendation type", "Eligible", "Not eligible", "Not known yet", "Total"], rows)
    if materials.stock_to_oar_note:
        sheet.append([materials.stock_to_oar_note])

    # --- SAP adoption, by type ----------------------------------------------------------------------
    _section(sheet, "SAP adoption by recommendation type", "Counted over the Adoption sheets of this workbook.")
    headers = ["Recommendation type", "Tracked", "Adopted", "Partially adopted", "Not adopted",
               "Pending: handed to SAP, no result yet", "Pending: not yet handed to SAP", "Unknown",
               "Adopted by quarter end"]
    rows = []
    totals = [0] * (len(headers) - 1)
    for type_label in TYPES:
        items = materials.adoption.get(type_label, [])
        status = _tally(items, STATUS)
        pending_handed = sum(1 for r in items if r[STATUS] == PENDING and r[STAGE] == HANDED)
        figures = [
            len(items), status.get("Adopted", 0), status.get("Partially adopted", 0), status.get("Not adopted", 0),
            pending_handed, status.get(PENDING, 0) - pending_handed, status.get(UNKNOWN, 0),
            sum(1 for r in items if r[ADOPTED_BY_END] == "Yes"),
        ]
        totals = [a + b for a, b in zip(totals, figures)]
        rows.append([type_label, *figures])
    rows.append(["All three", *totals])
    _table(sheet, headers, rows)


def _write_cards_and_charts(sheet: Worksheet, management) -> None:
    # --- KPI cards -----------------------------------------------------------------------------------
    _section(sheet, "KPI cards", "As on the report page. Working capital: a minus is cash released, a plus is cash tied up.")
    _table(
        sheet, ["Card", "Value", "Unit", "Out of", "Covers"],
        [
            [card.title, _card_value(card), card.unit, _na(card.denominator) if card.denominator_label else "",
             card.period_label]
            for card in _page_cards(management.kpis)
        ],
    )

    # --- Chart: Stockout risk distribution -----------------------------------------------------------
    stockout = management.position.stockout
    _section(sheet, "Chart: Stockout risk distribution")
    if stockout.stale or stockout.as_of is None:
        sheet.append([f"Not measured for this period. {stockout.stale_note or ''}".strip()])
    else:
        _facts(sheet, [
            ("At stockout risk", stockout.at_risk), ("Not at risk", stockout.evaluated - stockout.at_risk),
            ("Could not be judged (missing data)", stockout.insufficient_data), ("Judged", stockout.evaluated),
            ("Measured as of", _iso(stockout.as_of)),
        ])

    # --- Charts: by plant ----------------------------------------------------------------------------
    _section(sheet, "Chart: Stockout risk by plant and Excess inventory by plant")
    _table(
        sheet, ["Plant", "At stockout risk", "Judged", "Could not be judged", "Excess candidates", "Excess opportunity"],
        [
            ["All plants" if entry.plant is None else entry.plant, entry.figures.stockout.at_risk,
             entry.figures.stockout.evaluated, entry.figures.stockout.insufficient_data, entry.figures.excess_count,
             _na(entry.figures.excess_opportunity)]
            for entry in management.plant_positions
        ],
    )

    # --- Chart: Approval status ----------------------------------------------------------------------
    adoption = management.adoption
    _section(sheet, "Chart: Approval status", "Where the quarter's recommendations stand in the approval chain.")
    if adoption.stages is None:
        sheet.append([NOT_AVAILABLE])
    else:
        stages = adoption.stages
        _table(sheet, ["Stage", "Recommendations"], [
            ["Not yet submitted", stages.not_submitted], ["Awaiting approval", stages.awaiting_approval],
            ["Adjusted in the chain", stages.adjusted_in_chain], ["Approved, awaiting SAP", stages.approved_awaiting_sap],
            ["Implemented in SAP", stages.implemented_in_sap], ["Rejected or sent back", stages.rejected_or_sent_back],
            ["Other status", stages.other], ["Total", stages.total],
        ])

    # --- Chart: SAP adoption -------------------------------------------------------------------------
    _section(
        sheet, "Chart: SAP adoption",
        "The report page's chart: the quarter's recommendations with a change to adopt (Stock item to OAR requests "
        "handed to SAP in the quarter included). Pending here is everything with no SAP result yet, approved or not.",
    )
    _facts(sheet, [
        ("Tracked", _na(adoption.tracked)), ("Adopted", _na(adoption.adopted)),
        ("Partially adopted", _na(adoption.partially_adopted)), ("Not adopted", _na(adoption.not_adopted)),
        ("Pending", _na(adoption.pending)),
        ("Adoption rate", _na(adoption.adoption_rate)),
        ("Awaiting an approval decision", adoption.pending_approvals),
    ])

    # --- Chart: Activity in the quarter --------------------------------------------------------------
    _section(sheet, "Chart: Activity in the quarter")
    _table(
        sheet, ["Activity", "Quarter total", "Unit"],
        [[row.label, _na(row.quarter_total), row.unit] for row in management.monthly_activity.rows],
    )
