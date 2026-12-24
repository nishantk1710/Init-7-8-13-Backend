"""A final quarterly report's material lists are saved with it, as they stood at the quarter's end.

The case this guards: on 1 Dec the Q4 report is final and material A is pending approval, not adopted. On 15 Jan A is
approved and SAP adopts it. Opening the Q4 report on 20 Jan must still show A as pending and not adopted -- the
adoption is Q1 2027's -- while Q1 2027's (live) lists show it adopted.

Offline: in-memory SQLite, the real routes, generator, repository and freezing, synthetic rows only.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select

from app.api.i7 import reports as reports_api
from app.initiatives.i7.reporting.repository import save_report
from app.initiatives.i7.reporting.service import generate_quarterly_report
from app.main import app
from app.models.i7_recommendation import Recommendation, SapAdoptionResult
from app.models.i7_reporting import QuarterlyReportMaterial
from tests.i7.reporting.quarterly_fixtures import UTC, at, ledger_event, make_factory, rec, stub_stockout

Q4 = "Q4 2026"
MATERIALS = f"/api/v1/i7/reports/quarterly/{Q4}/materials"


@pytest.fixture(autouse=True)
def _stockout(monkeypatch):
    stub_stockout(monkeypatch)


@pytest.fixture
def factory():
    return make_factory()


@pytest.fixture
def client(factory):
    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[reports_api.get_session] = session_override
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.pop(reports_api.get_session, None)


def oar(material: str, generated_at: datetime, **kw) -> Recommendation:
    row = rec(material, generated_at, **kw)
    row.is_oar, row.conversion_eligibility = True, "ELIGIBLE"
    return row


def adopted(material: str, day: date, *, run: int = 1) -> SapAdoptionResult:
    return SapAdoptionResult(
        recommendation_id=f"REC-{material}-1300-{run}", status="ADOPTED", adopted_on=day, finalised_on=day,
        window_start=day, sap_material_number=material, sap_plant_code="1300",
    )


def finalise_q4(factory, today: date = date(2026, 12, 1)) -> None:
    """What the nightly step, the API or the CLI does on 1 Dec: generate Q4 2026 and save it -- final, so frozen."""
    now = datetime(today.year, today.month, today.day, 0, 5, tzinfo=UTC)
    with factory() as session:
        report = generate_quarterly_report(session, Q4, today=today, generated_at=now)
        save_report(session, Q4, report, status="COMPLETED")
        session.commit()


@pytest.fixture
def q4_closed(factory):
    """Q4 2026 (1 Sep - 30 Nov): A in approval, B adopted on 20 Nov, C an eligible OAR material."""
    with factory() as session:
        session.add_all([
            rec("A", at(2026, 10, 10), status="PENDING_APPROVAL"),
            rec("B", at(2026, 10, 10), status="SAP_EXECUTION_PENDING"),
            oar("C", at(2026, 10, 12)),
            adopted("B", date(2026, 11, 20)),
            ledger_event("REC-A-1300-1", "SUBMIT", at(2026, 10, 20)),
        ])
        session.commit()
    finalise_q4(factory)
    return factory


def next_quarter_happens(factory) -> None:
    """15 Jan 2027: A is approved, handed to SAP, and SAP adopts it."""
    with factory() as session:
        row = session.execute(select(Recommendation).where(Recommendation.sap_material_number == "A")).scalar_one()
        row.status = "SAP_EXECUTION_PENDING"
        session.add_all([
            ledger_event("REC-A-1300-1", "APPROVE", at(2027, 1, 15), new_status="APPROVED"),
            adopted("A", date(2027, 1, 15)),
        ])
        session.commit()


def materials(client, url: str = MATERIALS, **params):
    response = client.get(url, params=params)
    assert response.status_code == 200, response.text
    return response.headers["X-Report-Materials"], {i["material"]: i["status"] for i in response.json()["items"]}


def test_the_closed_quarter_keeps_its_lists_as_they_stood_at_its_end(client, q4_closed):
    before = materials(client), materials(client, adopted_in_sap="true")
    next_quarter_happens(q4_closed)

    # 20 Jan: the Q4 report's lists are unchanged -- A still pending, and not adopted in Q4.
    assert materials(client) == before[0] == ("frozen", {"A": "PENDING_APPROVAL", "B": "SAP_EXECUTION_PENDING", "C": "READY_FOR_REVIEW"})
    assert materials(client, adopted_in_sap="true") == before[1] == ("frozen", {"B": "SAP_EXECUTION_PENDING"})


def test_the_next_quarter_counts_the_adoption_once(client, q4_closed):
    next_quarter_happens(q4_closed)
    source, adopted_in_q1 = materials(client, "/api/v1/i7/reports/quarterly/Q1 2027/materials", adopted_in_sap="true")
    assert source == "live"  # Q1 2027 is still running
    assert "A" in adopted_in_q1  # carried forward into Q1 2027 and adopted there


def test_the_eligible_oar_list_is_saved_too(client, q4_closed):
    source, rows = materials(client, type="oar", conversion_eligibility="ELIGIBLE", has_recommended="true")
    assert (source, set(rows)) == ("frozen", {"C"})


def test_status_and_search_filters_read_the_status_at_the_quarters_end(client, q4_closed):
    next_quarter_happens(q4_closed)
    assert set(materials(client, status_group="In Approval")[1]) == {"A"}  # pending on 30 Nov, approved since
    assert set(materials(client, status_group="Approved")[1]) == {"B"}
    assert set(materials(client, search="c")[1]) == {"C"}


def test_the_saved_rows_are_written_once(q4_closed):
    with q4_closed() as session:
        first = sorted(session.execute(select(QuarterlyReportMaterial.id)).scalars())
    next_quarter_happens(q4_closed)
    finalise_q4(q4_closed, date(2026, 12, 3))  # a forced save of the final report is refused, so nothing is rewritten
    with q4_closed() as session:
        assert sorted(session.execute(select(QuarterlyReportMaterial.id)).scalars()) == first


def test_a_final_report_is_never_overwritten_by_a_later_save(q4_closed):
    """A direct save (or a request that raced past the API/CLI's is_final check) must not replace the final report with
    one recomputed after the next quarter's events, nor flip it to FAILED while its saved lists stay."""
    from app.initiatives.i7.reporting.repository import get_report

    with q4_closed() as session:
        row = get_report(session, Q4)
        before = (row.generated_at, row.report_json, row.status, row.materials_frozen_at, row.reverse_frozen_at)
    next_quarter_happens(q4_closed)  # a Q1 2027 adoption lands after Q4 closed
    finalise_q4(q4_closed, date(2027, 1, 20))  # ...and someone saves Q4 again, as COMPLETED
    with q4_closed() as session:
        report = generate_quarterly_report(session, Q4, today=date(2027, 1, 20), generated_at=datetime(2027, 1, 20, tzinfo=UTC))
        save_report(session, Q4, report, status="FAILED", error="boom")  # and as FAILED
        session.commit()
    with q4_closed() as session:
        row = get_report(session, Q4)
        assert (row.generated_at, row.report_json, row.status, row.materials_frozen_at, row.reverse_frozen_at) == before
        assert row.error is None


def test_a_non_final_report_is_still_overwritten_by_a_new_save(factory):
    """The guard is for FINAL reports only: one generated before the quarter closed is refreshed as before."""
    from app.initiatives.i7.reporting.repository import get_report

    with factory() as session:
        session.add(rec("A", at(2026, 10, 10), status="PENDING_APPROVAL"))
        session.commit()
    finalise_q4(factory, date(2026, 11, 15))  # the quarter is still open: not final
    with factory() as session:
        first = get_report(session, Q4).generated_at
    finalise_q4(factory, date(2026, 11, 20))
    with factory() as session:
        row = get_report(session, Q4)
        assert row.generated_at > first
        assert row.materials_frozen_at is None


def test_a_report_still_in_progress_reads_the_live_lists(client, factory):
    with factory() as session:
        session.add(rec("A", at(2026, 10, 10), status="PENDING_APPROVAL"))
        session.commit()
    finalise_q4(factory, date(2026, 11, 15))  # generated while Q4 was running: partial, not final
    assert materials(client)[0] == "live"
    with factory() as session:
        assert session.execute(select(QuarterlyReportMaterial)).first() is None


def test_the_excel_adoption_sheets_say_what_was_adopted_by_the_quarters_end(client, q4_closed):
    next_quarter_happens(q4_closed)
    response = client.get(f"/api/v1/i7/reports/quarterly/{Q4}/export")
    assert response.status_code == 200
    from io import BytesIO

    workbook = load_workbook(BytesIO(response.content))
    by_end = {}
    for name in ("Adoption - Stock item", "Adoption - OAR to Stock item"):
        header, *body = list(workbook[name].iter_rows(values_only=True))
        for row in body:
            cells = dict(zip(header, row))
            by_end[cells["Material Number"]] = cells["Adopted by Quarter End"]
    assert by_end.get("B") == "Yes"
    assert by_end.get("A") == "No"  # A's January adoption is not Q4's


def test_a_filter_the_saved_lists_cannot_answer_is_refused_not_answered_live(client, q4_closed):
    response = client.get(MATERIALS, params={"has_recommended": "true"})
    assert response.status_code == 400


def _sheet_materials(workbook, name: str) -> set[str]:
    header, *body = list(workbook[name].iter_rows(values_only=True))
    return {dict(zip(header, row))["Material Number"] for row in body}


def test_every_recommendation_of_the_report_is_saved_and_the_excel_keeps_listing_it(client, factory):
    """D was generated in August and was still pending approval on 30 Nov, so it is carried into Q4. In January it is
    rejected: the live population no longer carries it, but the final Q4 report -- its saved rows, its list and its
    Excel sheets -- still does."""
    with factory() as session:
        session.add_all([
            rec("A", at(2026, 10, 10), status="PENDING_APPROVAL"),
            rec("D", at(2026, 8, 10), status="PENDING_APPROVAL"),
            ledger_event("REC-D-1300-1", "SUBMIT", at(2026, 8, 20)),
        ])
        session.commit()
    finalise_q4(factory)

    with factory() as session:
        saved = set(session.execute(select(QuarterlyReportMaterial.sap_material_number)).scalars())
    assert saved == {"A", "D"}  # the whole population, carried-forward D included

    with factory() as session:  # 10 Jan 2027: D is rejected
        row = session.execute(select(Recommendation).where(Recommendation.sap_material_number == "D")).scalar_one()
        row.status = "REJECTED"
        session.add(ledger_event("REC-D-1300-1", "REJECT", at(2027, 1, 10), new_status="REJECTED"))
        session.commit()

    assert materials(client) == ("frozen", {"A": "PENDING_APPROVAL", "D": "PENDING_APPROVAL"})

    response = client.get(f"/api/v1/i7/reports/quarterly/{Q4}/export")
    assert response.status_code == 200
    from io import BytesIO

    workbook = load_workbook(BytesIO(response.content))
    assert _sheet_materials(workbook, "Rec - Stock item") == {"A", "D"}
    assert _sheet_materials(workbook, "Adoption - Stock item") == {"A", "D"}
    notes = [row[0] for row in workbook["Metadata"].iter_rows(values_only=True) if row and row[0]]
    assert any(str(n).startswith("This report is final") for n in notes)


def test_the_stock_item_to_oar_rows_are_saved_and_survive_the_runs_rows_being_pruned(client, factory):
    from decimal import Decimal

    from sqlalchemy import delete

    from app.initiatives.i7.reporting import recommendations_export as layout
    from app.models.i7_reporting import QuarterlyReportReverseMaterial
    from app.models.i7_reverse import ReverseRecommendation, ReverseRun

    with factory() as session:
        session.add(rec("A", at(2026, 10, 10), status="PENDING_APPROVAL"))
        session.add(ReverseRun(id=7, status="succeeded", started_at=at(2026, 11, 20), anchor_month=date(2026, 10, 1)))
        session.add(ReverseRecommendation(
            run_id=7, sort_order=0, sap_material_number="OARME", sap_plant_code="1300", mrp_type="VB",
            category="Recommended for OAR", reason="sparse_recurring_demand", detail="d", decision_rule=1,
            issues_latest_12m=1, months_with_use_12m=1, issues_prior_12m=0, lifetime_months_with_use=1,
            lead_time_bucket="<90", unit_price=Decimal("10"), minbe=Decimal("20"), mabst=Decimal("40"),
        ))
        session.commit()
    finalise_q4(factory)  # final: the Stock item to OAR rows are saved with it
    with factory() as session:
        [saved] = session.execute(select(QuarterlyReportReverseMaterial)).scalars()
        assert (saved.sap_material_number, saved.run_id, saved.convert_to_oar) == ("OARME", 7, True)
        # The pipeline prunes the run's own rows later (snapshot.KEEP_RUNS); a newer run now exists too.
        session.execute(delete(ReverseRecommendation).where(ReverseRecommendation.run_id == 7))
        session.add(ReverseRun(id=8, status="succeeded", started_at=at(2027, 1, 10), anchor_month=date(2027, 1, 1)))
        session.add(ReverseRecommendation(
            run_id=8, sort_order=0, sap_material_number="LATER", sap_plant_code="1300", mrp_type="VB",
            category="Recommended for OAR", reason="sparse_recurring_demand", detail="d", decision_rule=1,
            issues_latest_12m=1, months_with_use_12m=1, issues_prior_12m=0, lifetime_months_with_use=1,
            lead_time_bucket="<90", unit_price=Decimal("10"), minbe=Decimal("20"), mabst=Decimal("40"),
        ))
        session.commit()

    response = client.get(f"/api/v1/i7/reports/quarterly/{Q4}/export")
    assert response.status_code == 200, response.text
    import io

    sheet = load_workbook(io.BytesIO(response.content))["Rec - Stock item to OAR"]
    header, *body = [list(r) for r in sheet.iter_rows(values_only=True)]
    assert [dict(zip(header, r))[layout.MATERIAL] for r in body] == ["OARME"]  # the saved row, not the newer run's
    row = dict(zip(header, body[0]))
    assert row[layout.RECOMMENDED_ROP] == 0 and row[layout.VALUE_CHANGE] == -200
