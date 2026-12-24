"""The Recommendations Excel export's workbook (the endpoint itself needs the database, which is not
reachable locally, so the workbook is built and read back here, and the row mapping is driven with an
unsaved Recommendation)."""

from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.api.i7.recommendations import export_reason, export_row, router
from app.initiatives.i7.reporting.recommendations_export import (
    CONVERSION_COLUMNS,
    SHEET_NAME,
    STOCK_ITEM_COLUMNS,
    build_recommendations_workbook,
    confidence_label,
    eligibility_label,
    value_change_cell,
    value_change_type,
)
from app.models.i7_recommendation import Recommendation

STOCK_ITEM_ORDER = [
    "Material Number",
    "Material Description",
    "Plant",
    "MRP Type",
    "Criticality",
    "Consumption (12 Month)",
    "Recommendation Type",
    "Current ROP (SAP)",
    "Current Max Stock (SAP)",
    "Recommended ROP",
    "Recommended Max Stock",
    "Unit Price",
    "Currency",
    "Value Change",
    "Value Change Type",
    "Reason",
    "Counted in Working Capital",
]


def _row(**over):
    base = {
        "Material Number": "000000000800000001",
        "Material Description": "Bearing, 6205",
        "Plant": "1300",
        "MRP Type": "V1",
        "Criticality": "High",
        "Consumption (12 Month)": Decimal("1240"),
        "Recommendation Type": "Stock item",
        "Current ROP (SAP)": Decimal("10.500"),
        "Current Max Stock (SAP)": Decimal("0"),
        "Recommended ROP": Decimal("12"),
        "Recommended Max Stock": None,
        "Unit Price": Decimal("250.5000"),
        "Currency": "ZAR",
        "Value Change": Decimal("-375.75"),
        "Value Change Type": "Tie up",
        "Reason": "Sized from the forecast.",
        "Counted in Working Capital": "Yes",
    }
    base.update(over)
    return base


def _sheet(rows, columns=STOCK_ITEM_COLUMNS):
    return load_workbook(build_recommendations_workbook(rows, columns))[SHEET_NAME]


def _cells(sheet, row=2):
    return {sheet.cell(1, c).value: sheet.cell(row, c) for c in range(1, sheet.max_column + 1)}


def test_the_stock_item_layout_is_in_the_order_the_business_asked_for():
    assert list(STOCK_ITEM_COLUMNS) == STOCK_ITEM_ORDER
    assert [cell.value for cell in _sheet([_row()])[1]] == STOCK_ITEM_ORDER


def test_the_conversion_layout_adds_eligibility_and_confidence_after_the_type():
    expected = STOCK_ITEM_ORDER[:7] + ["Conversion Eligibility", "Confidence"] + STOCK_ITEM_ORDER[7:]
    assert list(CONVERSION_COLUMNS) == expected
    assert [cell.value for cell in _sheet([], CONVERSION_COLUMNS)[1]] == expected


def test_quantities_and_money_are_real_numbers_and_a_missing_one_reads_null_not_zero():
    row = _cells(_sheet([_row()]))
    assert row["Current ROP (SAP)"].value == 10.5 and row["Current ROP (SAP)"].data_type == "n"
    assert row["Current Max Stock (SAP)"].value == 0  # a real zero stays a zero
    assert row["Recommended Max Stock"].value == "null"  # no value says so
    assert row["Unit Price"].value == 250.5 and row["Unit Price"].number_format == "#,##0.00"
    assert row["Value Change"].value == -375.75


def test_consumption_shows_its_unit_but_stays_a_number():
    from app.initiatives.i7.reporting.recommendations_export import CONSUMPTION_UNIT

    sheet = load_workbook(
        build_recommendations_workbook(
            [
                _row(**{"Consumption (12 Month)": Decimal("104500"), CONSUMPTION_UNIT: "KG"}),
                _row(**{"Consumption (12 Month)": Decimal("2.5"), CONSUMPTION_UNIT: 'E"A'}),
                _row(**{"Consumption (12 Month)": Decimal("9")}),
            ]
        )
    )[SHEET_NAME]
    column = STOCK_ITEM_COLUMNS.index("Consumption (12 Month)") + 1
    cells = [sheet.cell(row=r, column=column) for r in (2, 3, 4)]
    assert [c.value for c in cells] == [104500, 2.5, 9]  # still numbers: sortable and summable
    assert cells[0].number_format == '#,##0 "KG"'
    assert cells[1].number_format == '#,##0.### "EA"'  # a quote in the unit cannot break the format
    assert cells[2].number_format == "#,##0"  # no unit known: as before
    assert CONSUMPTION_UNIT not in [c.value for c in sheet[1]]  # the unit is not a column


@pytest.mark.parametrize("months,header", [(6, "Consumption (6 Month)"), (12, "Consumption (12 Month)"), (24, "Consumption (24 Month)")])
def test_the_consumption_column_is_named_for_the_chosen_window(months, header):
    from app.initiatives.i7.reporting.recommendations_export import consumption_column, with_consumption_window

    assert consumption_column(months) == header
    columns = with_consumption_window(STOCK_ITEM_COLUMNS, months)
    assert columns.index(header) == STOCK_ITEM_COLUMNS.index("Consumption (12 Month)")  # same place in the layout
    assert len(columns) == len(STOCK_ITEM_COLUMNS)
    sheet = load_workbook(
        build_recommendations_workbook([_row(**{header: Decimal("40")})], columns)
    )[SHEET_NAME]
    assert [c.value for c in sheet[1]][columns.index(header)] == header
    assert sheet.cell(row=2, column=columns.index(header) + 1).value == 40


def test_only_6_12_and_24_months_are_offered():
    from app.initiatives.i7.reporting.recommendations_export import consumption_column

    with pytest.raises(ValueError):
        consumption_column(18)


def test_a_whole_quantity_has_no_trailing_decimal_point():
    """``#,##0.###`` shows 1 as "1." in Excel; a whole number gets ``#,##0``, a fraction keeps its decimals."""
    row = _cells(_sheet([_row(**{"Current ROP (SAP)": Decimal("1.000"), "Recommended ROP": Decimal("2.5")})]))
    assert row["Current ROP (SAP)"].number_format == "#,##0"
    assert row["Current Max Stock (SAP)"].number_format == "#,##0"  # a zero too
    assert row["Recommended ROP"].number_format == "#,##0.###"


def test_every_empty_cell_reads_null():
    row = _cells(_sheet([_row(**{"Unit Price": None, "Currency": None, "Value Change": None, "Value Change Type": None})]))
    assert [row[name].value for name in ("Unit Price", "Currency", "Value Change", "Value Change Type")] == ["null"] * 4


def test_a_release_is_negative_and_a_tie_up_positive():
    """The cell is the change in stock value; Value Change Type says which way it went."""
    assert value_change_cell(Decimal("500")) == Decimal("-500")
    assert value_change_cell(Decimal("-120")) == Decimal("120")
    assert value_change_cell(None) is None


def test_text_that_looks_like_a_formula_stays_text():
    row = _cells(_sheet([_row(**{"Material Description": "=SUM(A1:A9)", "Reason": "+1 more"})]))
    assert row["Material Description"].data_type == "s" and row["Material Description"].value == "=SUM(A1:A9)"
    assert row["Reason"].data_type == "s" and row["Reason"].value == "+1 more"


def test_control_characters_do_not_break_the_file():
    assert _cells(_sheet([_row(Reason="bad\x01char here")]))["Reason"].value == "badchar here"


def test_header_is_frozen_and_filterable_and_reason_wraps():
    sheet = _sheet([_row(), _row()])
    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref == f"A1:Q3"
    assert _cells(sheet)["Reason"].alignment.wrap_text is True


def test_no_rows_still_gives_a_valid_workbook_with_headers():
    sheet = _sheet([])
    assert [cell.value for cell in sheet[1]] == STOCK_ITEM_ORDER
    assert sheet.max_row == 1


@pytest.mark.parametrize(
    ("value", "label"),
    [(Decimal("10"), "Release value"), (Decimal("-0.01"), "Tie up"), (Decimal("0"), "No change"), (None, None)],
)
def test_value_change_type(value, label):
    assert value_change_type(value) == label


def test_eligibility_and_confidence_labels():
    assert [eligibility_label(c) for c in ("ELIGIBLE", "NOT_ELIGIBLE", "UNKNOWN", None)] == [
        "Eligible", "Not eligible", "Not known yet", "Not known yet"
    ]
    assert [confidence_label(c) for c in ("HIGH", "medium", None, " ")] == ["High", "Medium", None, None]


# --- the endpoint's row mapping --------------------------------------------------------------------------------------


def _rec(**over) -> Recommendation:
    base = dict(
        sap_material_number="000000000800000001",
        sap_plant_code="1300",
        is_oar=False,
        criticality="HIGH",
        current_rop=Decimal("10"),
        current_max_stock=Decimal("20"),
        recommended_rop=Decimal("6"),
        recommended_max_stock=Decimal("15"),
        unit_price=Decimal("100"),
        confidence="HIGH",
        conversion_eligibility="ELIGIBLE",
        conversion_detail="Issued 9 times in 12 months; criticality qualifies.",
        rationale_text="- Forecast demand is 2 a month.",
        factors_text=None,
    )
    base.update(over)
    return Recommendation(**base)


def _mapped(rec: Recommendation, value_change=Decimal("400")):
    return export_row(rec, description="Bearing", mrp_type="V1", currency="ZAR", value_change=value_change, counted="Yes")


def test_a_stock_item_row():
    row = _mapped(_rec())
    assert row["Recommendation Type"] == "Stock item"
    assert row["Conversion Eligibility"] is None and row["Confidence"] is None
    assert (row["MRP Type"], row["Currency"], row["Unit Price"]) == ("V1", "ZAR", Decimal("100"))
    assert (row["Value Change"], row["Value Change Type"]) == (Decimal("-400"), "Release value")
    assert row["Reason"] == "- Forecast demand is 2 a month."


def test_the_row_keys_its_consumption_by_the_window_and_carries_the_unit():
    row = export_row(
        _rec(), description="Bearing", mrp_type="V1", currency="ZAR", value_change=None, counted="Yes",
        consumption=Decimal("30"), consumption_unit="EA", consumption_months=24,
    )
    assert row["Consumption (24 Month)"] == Decimal("30") and "Consumption (12 Month)" not in row
    assert row["_consumption_unit"] == "EA"


def test_an_oar_row_carries_its_verdict_and_the_panel_reason():
    row = _mapped(_rec(is_oar=True), value_change=Decimal("-50"))
    assert row["Recommendation Type"] == "OAR to Stock item"
    assert (row["Conversion Eligibility"], row["Confidence"]) == ("Eligible", "High")
    assert row["Value Change Type"] == "Tie up"
    assert row["Reason"] == "Issued 9 times in 12 months; criticality qualifies.\n- Forecast demand is 2 a month."


def test_the_reason_falls_back_to_the_factors_when_nothing_was_written():
    assert export_reason(_rec(rationale_text=None, factors_text="Lead time 30 days")) == "Lead time 30 days"
    assert export_reason(_rec(is_oar=True, conversion_detail=None, rationale_text=None, factors_text=None)) is None


def test_export_route_is_registered_before_the_id_route():
    paths = [route.path for route in router.routes]
    assert paths.index("/recommendations/export") < paths.index("/recommendations/{recommendation_id}")
