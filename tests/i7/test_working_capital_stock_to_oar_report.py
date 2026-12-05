"""The report's two Stock item to OAR working capital figures: what SAP has adopted, and if every eligible one were adopted.

A stock item converted to OAR no longer holds its reorder point: its release is unit price x current reorder point (the
Working Capital formula with the recommended reorder point as 0). Reuses the Overview tests' SQLite set-up.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select

from app.initiatives.i7.kpi_formulas.resolved import load_active
from app.initiatives.i7.kpi_formulas.working_capital import stock_to_oar_release
from app.models.i7_recommendation import Recommendation, SapAdoptionResult
from app.models.i7_reverse import ReverseConversionRequest
from tests.i7.test_working_capital_stock_to_oar import NOW, db, request, run, stock, verdict  # noqa: F401 -- db is a fixture


def release(session, *, adopted_only):
    return stock_to_oar_release(session, select(Recommendation), load_active(session), adopted_only=adopted_only)


def adopt_request(session, material, status="ADOPTED"):
    """SAP adoption result for the material's conversion request, keyed as the nightly check keys it (REV-<id>)."""
    request_id = session.scalars(
        select(ReverseConversionRequest.id).where(ReverseConversionRequest.sap_material_number == material)
    ).one()
    session.add(SapAdoptionResult(recommendation_id=f"REV-{request_id}", status=status, evaluated_at=NOW))
    session.commit()


def test_if_all_eligible_were_adopted_counts_every_eligible_stock_item_at_its_whole_reorder_point(db):
    stock(db, "A", price="100", current="5")  # eligible: 100 x 5 = 500
    stock(db, "B", price="50", current="6")  # eligible: 50 x 6 = 300
    stock(db, "C", price="10", current="9")  # not eligible: left out
    stock(db, "D", price="10", current="9")  # eligible, but its request was rejected: left out
    stock(db, "O", price="10", current="9", is_oar=True)  # already OAR: not a stock item
    latest = run(db)
    for material in ("A", "B", "D", "O"):
        verdict(db, latest, material)
    verdict(db, latest, "C", category="Keep as stock item")
    request(db, "D", "REJECTED")

    figure = release(db, adopted_only=False)

    assert figure.amount == Decimal("800")
    assert figure.included_count == 2


def test_adopted_counts_only_conversions_the_sap_check_found_adopted(db):
    stock(db, "A", price="100", current="5")  # request adopted in SAP: 500
    stock(db, "B", price="50", current="6")  # request handed to SAP, not adopted yet: left out
    stock(db, "C", price="10", current="9")  # request partially adopted: left out
    for material in ("A", "B", "C"):
        request(db, material, "SAP_EXECUTION_PENDING")
    adopt_request(db, "A")
    adopt_request(db, "C", status="PARTIALLY_ADOPTED")

    figure = release(db, adopted_only=True)

    assert figure.amount == Decimal("500")
    assert figure.included_count == 1


def test_nothing_adopted_is_a_measured_zero_and_nothing_eligible_is_not_available(db):
    stock(db, "A")

    assert release(db, adopted_only=True).amount == Decimal(0)
    assert release(db, adopted_only=False).amount is None


def test_another_currency_is_left_out_not_converted(db):
    stock(db, "A", price="100", current="5", currency="USD")
    verdict(db, run(db), "A")

    figure = release(db, adopted_only=False)

    assert figure.amount is None and figure.excluded_count == 1
