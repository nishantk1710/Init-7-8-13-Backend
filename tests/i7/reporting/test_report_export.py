"""The quarterly report's Excel export: a Metadata sheet with every count the report page shows, then the quarter's
recommendations and SAP adoption tracking, one sheet per recommendation type.

A real report is generated end to end on SQLite (every I07 table), then exported and read back with openpyxl -- so what is
checked is the workbook a person opens, against the report the page and the PDF are drawn from.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  (registers every model on Base.metadata)
from app.initiatives.i7.reporting import kpi_definitions, snapshots
from app.initiatives.i7.reporting import service as report_service
from app.initiatives.i7.reporting.report_export import NOT_AVAILABLE, _PAGE_CARD_ORDER, _card_value, build_quarterly_report_workbook
from app.initiatives.i7.reporting.service import generate_quarterly_report
from app.initiatives.i7.stockout_risk.counts import StockoutRiskCounts
from app.models.base import Base
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation, SapAdoptionResult
from app.models.i7_staging import StagedConsumption



@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for name, table in Base.metadata.tables.items():
        if name.startswith("i7_") or name == "odata_refresh_completion":
            table.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


AFTER_Q4 = date(2027, 1, 15)  # Q4 2026 is complete


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    """The report is judged as of a fixed day, so the quarter is complete and the tests do not depend on the clock."""

    class FixedDate(date):
        @classmethod
        def today(cls):
            return AFTER_Q4

    monkeypatch.setattr(report_service, "date", FixedDate)


@pytest.fixture(autouse=True)
def stockout_never_built(monkeypatch):
    monkeypatch.setattr(
        kpi_definitions, "stockout_risk_counts",
        lambda session, base, **kw: StockoutRiskCounts(at_risk=0, evaluated=0, insufficient_data=0, as_of=None),
    )


def at(year, month, day=10):
    return datetime(year, month, day, 9, 0, tzinfo=timezone.utc)


def seed(db):
    db.add_all([
        Recommendation(
            recommendation_id=f"REC-{m}-1300-1", sap_material_number=m, sap_plant_code="1300", feature_run_id=1, forecast_run_id=1,
            inventory_run_id=1, oar_run_id=1, policy_id="p", policy_version=1, formula_version="f", status=status, impact_status="X",
            generated_at=at(2026, month), unit_price=Decimal("10"), current_rop=2, recommended_rop=12, current_max_stock=100,
            recommended_max_stock=60, current_safety_stock=1, recommended_safety_stock=3,
        )
        for m, month, status in (("A", 9, "READY_FOR_REVIEW"), ("B", 9, "PENDING_APPROVAL"), ("C", 10, "APPROVED"))
    ])
    db.add_all([
        ApprovalLedgerEntry(recommendation_id="REC-C-1300-1", recommendation_version=1, actor_id="u", actor_role="End User", action=action,
                            previous_status="READY_FOR_REVIEW", new_status="PENDING_APPROVAL", timestamp=when)
        for action, when in (("SUBMIT", at(2026, 10, 12)), ("APPROVE", at(2026, 10, 20)))
    ])
    db.add(StagedConsumption(sap_material_number="A", sap_plant_code="1300", period=date(2026, 9, 1), quantity=Decimal("5"),
                             unit_of_measure="EA", movement_count=3, issue_count=3, reversal_count=0, staging_run_id=1, source_table="n_mseg"))
    db.commit()


def generated(db, *, capture=False):
    seed(db)
    if capture:
        snapshots.capture_month(db, date(2026, 9, 1), today=date(2026, 10, 3))
    return generate_quarterly_report(db, "Q4 2026")


def workbook(report):
    return load_workbook(BytesIO(build_quarterly_report_workbook(report).getvalue()))


def rows(sheet):
    return [list(r) for r in sheet.iter_rows(values_only=True)]


def facts_of(sheet, start=1, count=None):
    """The (field, value) pairs of a sheet's leading facts table: the first two cells of each row."""
    pairs = [tuple(r[:2]) for r in rows(sheet)[start:]]
    out = {}
    for key, value in pairs:
        if key is None:
            break
        out[key] = value
        if count is not None and len(out) == count:
            break
    return out


def table_after(sheet, header_first_cell):
    """The rows of the table whose header row starts with ``header_first_cell``, up to the next blank row."""
    all_rows = rows(sheet)
    start = next(i for i, r in enumerate(all_rows) if r and r[0] == header_first_cell)
    out = []
    for r in all_rows[start + 1:]:
        if all(v is None for v in r):
            break
        out.append(r)
    return all_rows[start], out


# --- the sheets ------------------------------------------------------------------------------

# --- the workbook as downloaded --------------------------------------------------------------

from app.initiatives.i7.adoption_tracking.tracker import PlanningValuesReader  # noqa: E402
from app.initiatives.i7.reporting import recommendations_export as layout  # noqa: E402
from app.initiatives.i7.reporting.report_export import ADOPTION_COLUMNS, ADOPTION_SHEETS, REC_SHEETS  # noqa: E402

SHEETS = [
    "Metadata",
    "Rec - Stock item", "Rec - OAR to Stock item", "Rec - Stock item to OAR",
    "Adoption - Stock item", "Adoption - OAR to Stock item", "Adoption - Stock item to OAR",
]


@pytest.fixture(autouse=True)
def sap_now(monkeypatch):
    """SAP's current MARC values: C holds the recommended reorder point and max stock (12 / 60)."""
    values = {("C", "1300"): {"mrp_type": "VB", "minbe": "12", "mabst": "60"}}
    monkeypatch.setattr(PlanningValuesReader, "current", lambda self, material, plant: values.get((material, plant)))


def downloaded(db, report):
    """The workbook the endpoint sends: built with the database session."""
    return load_workbook(BytesIO(build_quarterly_report_workbook(report, db).getvalue()))


def table(sheet):
    header, *body = rows(sheet)
    return [dict(zip(header, row)) for row in body]


def hand_c_to_sap(db, *, adopted_on):
    """C's final approval handed it to SAP on 20 Oct; the nightly check found it adopted on ``adopted_on``."""
    c = db.query(Recommendation).filter_by(sap_material_number="C").one()
    c.status = "SAP_EXECUTION_PENDING"
    db.add(ApprovalLedgerEntry(
        recommendation_id="REC-C-1300-1", recommendation_version=1, actor_id="u2", actor_role="Plant Head", action="APPROVE",
        previous_status="PENDING_APPROVAL", new_status="SAP_EXECUTION_PENDING", timestamp=at(2026, 10, 21),
    ))
    db.add(SapAdoptionResult(
        recommendation_id="REC-C-1300-1", status="ADOPTED", evaluated_at=at(2026, 10, 25), adopted_on=adopted_on,
        window_start=date(2026, 10, 21), finalised_on=adopted_on,
    ))
    db.commit()


def test_the_sheets_are_metadata_then_recommendations_then_adoption(db):
    assert downloaded(db, generated(db)).sheetnames == SHEETS
    assert list(REC_SHEETS.values()) + list(ADOPTION_SHEETS.values()) == SHEETS[1:]


def test_without_the_database_only_the_metadata_sheet_is_written(db):
    assert workbook(generated(db)).sheetnames == ["Metadata"]


def test_the_metadata_sheet_opens_with_the_report_identity(db):
    report = generated(db)
    meta = facts_of(downloaded(db, report)["Metadata"])
    assert meta == {
        "Quarter": "Q4 2026", "Period Start": "2026-09-01", "Period End": "2026-11-30",
        "Generated At": report.metadata.generated_at.isoformat(),
    }


def test_the_stock_item_sheet_has_the_recommendations_page_columns_and_values(db):
    sheet = downloaded(db, generated(db))["Rec - Stock item"]
    assert rows(sheet)[0] == list(layout.STOCK_ITEM_COLUMNS)
    by_material = {r[layout.MATERIAL]: r for r in table(sheet)}
    assert sorted(by_material) == ["A", "B", "C"]
    a = by_material["A"]
    assert (a[layout.CURRENT_ROP], a[layout.RECOMMENDED_ROP], a[layout.CURRENT_MAX], a[layout.RECOMMENDED_MAX]) == (2, 12, 100, 60)
    # No SAP currency staged for A, so the page (and the sheet) cannot value it: "null", never 0.
    assert a[layout.VALUE_CHANGE] == layout.EMPTY


def test_the_oar_sheet_uses_the_conversion_columns(db):
    sheet = downloaded(db, generated(db))["Rec - OAR to Stock item"]
    assert rows(sheet)[0] == list(layout.CONVERSION_COLUMNS)


def test_every_kpi_card_of_the_page_is_on_the_metadata_sheet(db):
    report = generated(db)
    header, body = table_after(downloaded(db, report)["Metadata"], "Card")
    shown = [c for key in _PAGE_CARD_ORDER for c in report.management.kpis if c.key == key]
    assert [r[0] for r in body] == [c.title for c in shown]
    for row, card in zip(body, shown):
        assert row[1] == (_card_value(card) if _card_value(card) == NOT_AVAILABLE else row[1])
        assert row[2] == card.unit


def test_the_metadata_sheet_has_every_charts_figures(db):
    meta = rows(downloaded(db, generated(db))["Metadata"])
    titles = [r[0] for r in meta if r and isinstance(r[0], str) and r[0].startswith("Chart: ")]
    assert titles == [
        "Chart: Stockout risk distribution", "Chart: Stockout risk by plant and Excess inventory by plant",
        "Chart: Approval status", "Chart: SAP adoption", "Chart: Activity in the quarter",
    ]
    _, stages = table_after(downloaded(db, generated_again(db))["Metadata"], "Stage")
    assert dict((r[0], r[1]) for r in stages)["Total"] == 3


def generated_again(db):
    return generate_quarterly_report(db, "Q4 2026")


def test_adoption_sheet_shows_what_was_recommended_and_what_sap_adopted_with_both_value_changes(db):
    report = generated(db)
    hand_c_to_sap(db, adopted_on=date(2026, 10, 25))
    sheet = downloaded(db, report)["Adoption - Stock item"]
    assert rows(sheet)[0] == list(ADOPTION_COLUMNS)
    c = next(r for r in table(sheet) if r[layout.MATERIAL] == "C")
    assert c["Adoption Status"] == "Adopted" and c["Stage"] == "Handed to SAP" and c["Adopted by Quarter End"] == "Yes"
    assert (c["Recommended ROP"], c["Recommended Max Stock"]) == (12, 60)
    assert (c["Adopted (SAP Now): ROP"], c["Adopted (SAP Now): Max Stock"]) == (12, 60)
    # 10 x (12 - 2) tied up: a plus, for the recommendation and for what SAP adopted alike.
    assert c["Recommended Value Change: ROP"] == 100 and c["Adopted Value Change: ROP"] == 100
    a = next(r for r in table(sheet) if r[layout.MATERIAL] == "A")
    assert a["Adoption Status"] == "Pending" and a["Stage"] == "Not yet handed to SAP"
    assert a["Adopted (SAP Now): ROP"] == layout.EMPTY  # SAP is not read before the hand-over


def test_an_adoption_after_the_quarter_is_not_adopted_by_its_end(db):
    report = generated(db)
    hand_c_to_sap(db, adopted_on=date(2026, 12, 3))
    c = next(r for r in table(downloaded(db, report)["Adoption - Stock item"]) if r[layout.MATERIAL] == "C")
    assert c["Adoption Status"] == "Adopted" and c["Adopted by Quarter End"] == "No"


def test_the_adoption_counts_by_type_add_up_the_adoption_sheets(db):
    report = generated(db)
    hand_c_to_sap(db, adopted_on=date(2026, 10, 25))
    header, body = table_after(downloaded(db, report)["Metadata"], "Recommendation type")
    # The first "Recommendation type" table is the recommendations one; the adoption table is the one with "Tracked".
    meta = rows(downloaded(db, report)["Metadata"])
    start = next(i for i, r in enumerate(meta) if r and r[0] == "Recommendation type" and "Tracked" in r)
    header = meta[start]
    by_type = {r[0]: dict(zip(header, r)) for r in meta[start + 1:start + 5]}
    stock = by_type[layout.TYPE_STOCK_ITEM]
    assert (stock["Tracked"], stock["Adopted"], stock["Pending: not yet handed to SAP"], stock["Adopted by quarter end"]) == (3, 1, 2, 1)
    assert by_type["All three"]["Tracked"] == sum(by_type[t]["Tracked"] for t in (
        layout.TYPE_STOCK_ITEM, layout.TYPE_OAR_TO_STOCK_ITEM, layout.TYPE_STOCK_ITEM_TO_OAR))


def test_with_no_min_max_to_oar_run_the_stock_item_to_oar_sheets_are_empty_and_say_why(db):
    wb = downloaded(db, generated(db))
    assert rows(wb["Rec - Stock item to OAR"]) == [list(layout.CONVERSION_COLUMNS)]
    assert rows(wb["Adoption - Stock item to OAR"]) == [list(ADOPTION_COLUMNS)]
    assert any(r and isinstance(r[0], str) and r[0].startswith("No Min-Max to OAR run") for r in rows(wb["Metadata"]))


def test_when_the_run_in_force_has_lost_its_rows_the_latest_run_fills_the_stock_item_to_oar_sheets(db):
    from app.models.i7_reverse import ReverseRecommendation, ReverseRun

    report = generated(db)
    db.add_all([
        ReverseRun(id=5, status="succeeded", started_at=at(2026, 10), anchor_month=date(2026, 9, 1)),  # rows pruned
        ReverseRun(id=6, status="succeeded", started_at=at(2026, 12, 15), anchor_month=date(2026, 12, 1)),
    ])
    db.add(ReverseRecommendation(
        run_id=6, sort_order=1, sap_material_number="LATER", sap_plant_code="1300", mrp_type="VB",
        category="Recommended for OAR", reason=REASON, detail="d", decision_rule=1, issues_latest_12m=1,
        months_with_use_12m=1, issues_prior_12m=0, lifetime_months_with_use=1, lead_time_bucket="<90",
        unit_price=Decimal("10"), minbe=Decimal("20"), mabst=Decimal("40"),
    ))
    db.commit()

    wb = downloaded(db, report)
    [rec] = table(wb["Rec - Stock item to OAR"])
    assert rec[layout.MATERIAL] == "LATER"
    assert rec[layout.RECOMMENDED_ROP] == 0 and rec[layout.VALUE_CHANGE] == -200
    assert any(r and isinstance(r[0], str) and "latest run instead" in r[0] for r in rows(wb["Metadata"]))


def test_the_export_is_a_valid_workbook_with_no_none_in_a_figure_cell(db):
    wb = downloaded(db, generated(db))
    for name in SHEETS[1:]:
        for row in rows(wb[name])[1:]:
            assert None not in row  # a missing value reads "null", never a blank


REASON = "sparse_recurring_demand"  # a stored reason code (reverse_conversion.service.REASON_BY_CODE)


def test_the_stock_item_to_oar_sheets_come_from_the_run_in_force_at_the_quarters_end(db):
    from app.models.i7_reverse import ReverseApprovalLedger, ReverseConversionRequest, ReverseRecommendation, ReverseRun

    report = generated(db)
    db.add_all([
        ReverseRun(id=5, status="succeeded", started_at=at(2026, 10), anchor_month=date(2026, 9, 1)),
        ReverseRun(id=6, status="succeeded", started_at=at(2026, 12, 15), anchor_month=date(2026, 12, 1)),  # next quarter's
    ])
    for run_id, material in ((5, "OARME"), (6, "LATER")):
        db.add(ReverseRecommendation(
            run_id=run_id, sort_order=1, sap_material_number=material, sap_plant_code="1300", mrp_type="VB",
            category="Recommended for OAR", reason=REASON, detail="d", decision_rule=1, issues_latest_12m=1,
            months_with_use_12m=1, issues_prior_12m=0, lifetime_months_with_use=1, lead_time_bucket="<90",
            unit_price=Decimal("10"), minbe=Decimal("20"), mabst=Decimal("40"),
        ))
    request = ReverseConversionRequest(
        sap_material_number="OARME", sap_plant_code="1300", status="SAP_EXECUTION_PENDING", run_id=5, reason="SPARSE",
        detail="d", submitted_by="u",
    )
    db.add(request)
    db.commit()
    db.add(ReverseApprovalLedger(
        request_id=request.id, actor_id="u2", actor_role="Plant Head", action="APPROVE", previous_status="PENDING_APPROVAL",
        new_status="SAP_EXECUTION_PENDING", timestamp=at(2026, 10, 22),
    ))
    db.add(SapAdoptionResult(recommendation_id=f"REV-{request.id}", status="ADOPTED", subject_type="STOCK_TO_OAR",
                             evaluated_at=at(2026, 10, 25), adopted_on=date(2026, 10, 25)))
    db.commit()

    wb = downloaded(db, report)
    [rec] = table(wb["Rec - Stock item to OAR"])
    assert rec[layout.MATERIAL] == "OARME" and rec[layout.CONVERSION_ELIGIBILITY] == layout.ELIGIBLE
    assert rec[layout.VALUE_CHANGE] == -200  # converting releases 10 x 20: a minus
    [tracked] = table(wb["Adoption - Stock item to OAR"])
    assert tracked[layout.MATERIAL] == "OARME" and tracked["Adopted by Quarter End"] == "Yes"
    assert tracked["Recommended Value Change: ROP"] == -200
