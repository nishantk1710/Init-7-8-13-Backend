"""The Stock item to OAR tab's Excel export, and its "Counted in Working Capital" column.

The workbook itself needs no database. The flag is the Working Capital card's own rule, so it is tested against the
card's calculation (``working_capital_impact`` in Stock item to OAR mode) on SQLite, and the route is driven over a
calculated report with the database dependency pointed at the same SQLite.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from reverse_conversion_support import FakeSource, population
from sqlalchemy import select

from app.api.i7.reverse_conversion import get_reverse_report
from app.api.i7.reverse_conversion_excel import NO_RECOMMENDATION_NOTE, NOT_ELIGIBLE_NOTE, counted_labels
from app.core.db import get_db
from app.initiatives.i7.kpi_formulas.resolved import load_active
from app.initiatives.i7.kpi_formulas.working_capital import working_capital_impact
from app.initiatives.i7.policy.reverse_conversion import current_reverse_conversion_policy
from app.initiatives.i7.reverse_conversion.export import COUNTED_COLUMN, EXCEL_COLUMNS, EXCEL_SHEET, rows_to_xlsx
from app.initiatives.i7.reverse_conversion.metrics import resolve_anchor
from app.initiatives.i7.reverse_conversion.service import build_report, clear_report_cache
from app.main import app
from app.models.i7_recommendation import Recommendation
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models.i7_staging import StagedConsumption
from tests.i7.test_working_capital_stock_to_oar import TABLES, request, run, stock, verdict  # noqa: F401


@pytest.fixture
def db():
    """The working-capital tests' tables, plus the staged consumption the Consumption (12 Month) column reads."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (*TABLES, StagedConsumption):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session

URL = "/api/v1/i7/reverse-conversion/recommendations/export-excel"


@pytest.fixture
def report():
    clear_report_cache()
    source = FakeSource(*population(), data_loaded_at=datetime(2026, 11, 23, tzinfo=timezone.utc))
    anchor = resolve_anchor(latest_staged_month=date(2026, 11, 1), data_loaded_at=None, configured_anchor=date(2026, 10, 1))
    built = replace(
        build_report(source, current_reverse_conversion_policy(), anchor),
        generated_at=datetime(2026, 11, 26, 2, 30, tzinfo=timezone.utc),
        run_id=7,
    )
    yield built
    clear_report_cache()


def sheet_of(workbook: BytesIO):
    return load_workbook(workbook)[EXCEL_SHEET]


def as_dicts(sheet):
    header = [cell.value for cell in sheet[1]]
    return [dict(zip(header, [cell.value for cell in row])) for row in sheet.iter_rows(min_row=2)]


# --- the workbook ---------------------------------------------------------------------------------------------------


def test_the_columns_are_in_the_order_the_business_asked_for(report):
    expected = [
        "Material Number", "Material Description", "Plant", "MRP Type", "Criticality", "Consumption (12 Month)",
        "Recommendation Type",
        "Conversion Eligibility", "Confidence", "Current ROP (SAP)", "Current Max Stock (SAP)", "Recommended ROP",
        "Recommended Max Stock", "Unit Price", "Currency", "Value Change", "Value Change Type", "Reason",
        "Counted in Working Capital",
    ]
    assert list(EXCEL_COLUMNS) == expected
    sheet = sheet_of(rows_to_xlsx(report.rows, report.anchor, report.policy, {}))
    assert [cell.value for cell in sheet[1]] == expected


def test_each_row_reads_what_the_caller_said_and_no_when_it_said_nothing(report):
    labels = {("REC1", "1300"): "Yes", ("REC2", "1300"): "No - no price"}
    rows = as_dicts(sheet_of(rows_to_xlsx(report.rows, report.anchor, report.policy, labels)))
    by_material = {row["Material Number"]: row[COUNTED_COLUMN] for row in rows}

    assert by_material["REC1"] == "Yes" and by_material["REC2"] == "No - no price"
    assert by_material["REC3"] == "No"
    assert len(rows) == len(report.rows)


def test_an_eligible_row_goes_to_zero_and_releases_price_times_its_reorder_point(report):
    rows = {r["Material Number"]: r for r in as_dicts(sheet_of(rows_to_xlsx(report.rows, report.anchor, report.policy, {})))}
    rec1 = rows["REC1"]

    assert rec1["Recommendation Type"] == "Stock item to OAR" and rec1["Conversion Eligibility"] == "Eligible"
    assert (rec1["Current ROP (SAP)"], rec1["Current Max Stock (SAP)"]) == (3, 9)
    assert (rec1["Recommended ROP"], rec1["Recommended Max Stock"]) == (0, 0)
    # The release (10 x 3) is shown as a fall in stock value: negative.
    assert rec1["Unit Price"] == 10 and rec1["Value Change"] == -30 and rec1["Value Change Type"] == "Release value"
    assert rows["REC3"]["Unit Price"] == "null" and rows["REC3"]["Value Change"] == "null"  # no price: null, never 0


def test_a_not_eligible_row_stays_on_min_max_with_no_change(report):
    rows = {r["Material Number"]: r for r in as_dicts(sheet_of(rows_to_xlsx(report.rows, report.anchor, report.policy, {})))}
    prot = rows["PROT"]

    assert prot["Conversion Eligibility"] == "Not eligible" and prot["Confidence"] == "null"
    assert prot["Recommended ROP"] == "null" and prot["Value Change"] == "null"
    assert prot["Value Change Type"] == "No change"


def test_the_reason_is_the_reason_name_then_its_explanation(report):
    row = report.rows[0]
    reason = {r["Material Number"]: r["Reason"] for r in as_dicts(sheet_of(rows_to_xlsx([row], report.anchor, report.policy, {})))}
    assert reason[row.material].startswith(row.reason.value)
    if row.points:
        assert all(f"{label}: {text}" in reason[row.material] for label, text in row.points)
    else:
        assert row.detail in reason[row.material]


def test_text_that_looks_like_a_formula_stays_text(report):
    first = replace(report.rows[0], description="=SUM(A1:A9)")
    workbook = rows_to_xlsx([first], report.anchor, report.policy, {})
    cell = sheet_of(workbook).cell(2, EXCEL_COLUMNS.index("Material Description") + 1)

    assert cell.data_type == "s" and cell.value == "=SUM(A1:A9)"  # no apostrophe: the cell is text


def test_the_header_is_frozen_and_filterable_and_an_empty_export_is_still_a_valid_workbook(report):
    sheet = sheet_of(rows_to_xlsx(report.rows, report.anchor, report.policy, {}))
    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref.startswith("A1:") and sheet.auto_filter.ref.endswith(str(len(report.rows) + 1))
    assert sheet_of(rows_to_xlsx([], report.anchor, report.policy, {})).max_row == 1


# --- the flag is the card's own rule --------------------------------------------------------------------------------


def rows_for(report, *materials):
    return [row for row in report.rows if row.material in materials]


def test_the_flag_says_yes_or_the_reason_for_each_kind_of_row(report, db):  # noqa: F811
    stock(db, "REC1", price="100", current="5")  # priced in ZAR: counts
    stock(db, "REC2", price="1.00", current="5")  # a placeholder price
    stock(db, "REC3", price="100", current="5", currency="USD")  # a currency that cannot be stated in ZAR
    stock(db, "REC4", price="100", current="5")  # its conversion was rejected
    latest = run(db)
    for material in ("REC1", "REC2", "REC3", "REC4"):
        verdict(db, latest, material)
    request(db, "REC4", "REJECTED")

    labels = counted_labels(db, rows_for(report, "REC1", "REC2", "REC3", "REC4", "REC5", "PROT"))

    assert labels[("REC1", "1300")] == "Yes"
    assert labels[("REC2", "1300")].startswith("No - placeholder price")
    assert labels[("REC3", "1300")] == "No - price not in ZAR or NAD"
    assert labels[("REC4", "1300")] == "No - conversion request rejected"
    assert labels[("REC5", "1500")] == f"No - {NO_RECOMMENDATION_NOTE}"  # eligible, but no Stock item recommendation to value
    assert labels[("PROT", "1300")] == f"No - {NOT_ELIGIBLE_NOTE}"


def test_the_materials_flagged_yes_are_exactly_the_ones_the_card_counts(report, db):  # noqa: F811
    stock(db, "REC1", price="100", current="5")
    stock(db, "REC2", price="1.00", current="5")
    stock(db, "REC3", price="100", current="5", currency="USD")
    stock(db, "REC4", price="50", current="2")
    latest = run(db)
    for material in ("REC1", "REC2", "REC3", "REC4"):
        verdict(db, latest, material)

    labels = counted_labels(db, rows_for(report, "REC1", "REC2", "REC3", "REC4"))
    yes = {key[0] for key, label in labels.items() if label == "Yes"}
    card = working_capital_impact(db, select(Recommendation), load_active(db), stock_to_oar="replace")

    assert yes == {"REC1", "REC4"}
    assert card.included_count == len(yes) and card.amount == Decimal("500") + Decimal("100")


# --- the route ------------------------------------------------------------------------------------------------------


@pytest.fixture
def client(report, db):  # noqa: F811
    stock(db, "REC1", price="100", current="5")
    verdict(db, run(db), "REC1")
    app.dependency_overrides[get_reverse_report] = lambda: report
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.pop(get_reverse_report, None)
    app.dependency_overrides.pop(get_db, None)


def test_the_route_returns_an_xlsx_attachment_named_for_the_anchor(client):
    response = client.get(URL)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert response.headers["content-disposition"] == 'attachment; filename="i7-stock-item-to-oar-2026-10.xlsx"'
    rows = {r["Material Number"]: r for r in as_dicts(sheet_of(BytesIO(response.content)))}
    assert rows["REC1"][COUNTED_COLUMN] == "Yes"
    assert rows["REC2"][COUNTED_COLUMN] == f"No - {NO_RECOMMENDATION_NOTE}"
    assert rows["PROT"][COUNTED_COLUMN] == f"No - {NOT_ELIGIBLE_NOTE}"


def test_the_route_follows_the_same_filters_as_the_list_and_refuses_a_bad_one(client, report):
    eligible = as_dicts(sheet_of(BytesIO(client.get(URL, params={"eligibility": "eligible"}).content)))

    assert eligible and all(row["Conversion Eligibility"] == "Eligible" for row in eligible)
    assert {row["Material Number"] for row in as_dicts(sheet_of(BytesIO(client.get(URL, params={"search": "rec1"}).content)))} == {"REC1"}
    assert client.get(URL, params={"plant": "9999"}).status_code == 400


def test_the_csv_export_is_still_there_unchanged(client):
    assert client.get("/api/v1/i7/reverse-conversion/recommendations/export").headers["content-type"].startswith("text/csv")


def test_the_consumption_column_carries_the_units_used_in_the_rules_window(report):
    from decimal import Decimal

    from app.initiatives.i7.reverse_conversion.export import excel_row

    row = report.rows[0]
    assert excel_row(row, "Yes", Decimal("1240"))["Consumption (12 Month)"] == Decimal("1240")
    assert excel_row(row, "Yes")["Consumption (12 Month)"] is None  # not looked up: the sheet reads "null"
