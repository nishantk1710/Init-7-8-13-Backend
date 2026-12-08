"""The Adoption Tracking page's toggle -- OAR to Stock item, Stock item to OAR, Stock item -- as the list's ``type``
filter (GET /recommendations/adoption?type=...)."""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.i7 import adoption as adoption_api
from app.models.i7_recommendation import (
    ApprovalLedgerEntry, Recommendation, RecommendationVersion, SapAdoptionCheck, SapAdoptionResult,
)
from app.models.i7_reverse import ReverseApprovalLedger, ReverseConversionRequest, ReverseRecommendation, ReverseRun
from app.models.i7_staging import StagedMaterial, StagedMaterialPlant
from app.models.ingestion import ODataRefreshCompletion
from tests.i7.test_adoption_daily_check import add_recommendation, add_stock_to_oar_request, sap  # noqa: F401 -- sap is a fixture

assert sap  # the fixture, imported for its name


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (
        Recommendation, SapAdoptionResult, ApprovalLedgerEntry, SapAdoptionCheck, ODataRefreshCompletion,
        StagedMaterial, StagedMaterialPlant, ReverseConversionRequest, ReverseApprovalLedger, ReverseRecommendation,
        ReverseRun, RecommendationVersion,
    ):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def listing(factory, recommendation_type=None):
    with factory() as session:
        return adoption_api.list_adoption(
            session, page=1, page_size=50, status=None, plant=None, material=None, demand_class=None, is_oar=None,
            confidence=None, criticality=None, recommendation_type=recommendation_type,
        )


def seed(factory) -> None:
    with factory() as session:
        add_recommendation(session, "STOCK1")  # a stock item's reorder point / max stock change
        add_recommendation(session, "OAR1", is_oar=True, eligibility="ELIGIBLE")  # an OAR material moving to Min-Max
        add_stock_to_oar_request(session, "REV1")  # a stock item converting to OAR, handed to SAP


def test_each_toggle_lists_only_its_own_kind(factory, sap) -> None:
    seed(factory)

    stock = listing(factory, "stock_item")
    oar = listing(factory, "oar")
    reverse = listing(factory, "stock_to_oar")

    assert [(i.sap_material_number, i.recommendation_type) for i in stock.items] == [("STOCK1", "STOCK_ITEM")]
    assert [(i.sap_material_number, i.recommendation_type) for i in oar.items] == [("OAR1", "OAR_TO_STOCK")]
    assert [(i.sap_material_number, i.recommendation_type) for i in reverse.items] == [("REV1", "STOCK_TO_OAR")]
    assert (stock.total, oar.total, reverse.total) == (1, 1, 1)


def test_a_stock_item_to_oar_row_is_checked_against_the_oar_mrp_types_and_has_no_value_change(factory, sap) -> None:
    seed(factory)
    sap.set("REV1", rop=20, max_stock=40, mrp="ND")

    [row] = listing(factory, "stock_to_oar").items

    assert row.recommendation_id.startswith("REV-") and row.is_conversion_adoption
    assert row.values is None
    assert any(field.key == "mrp_type" for field in row.fields)


def test_no_type_keeps_the_page_as_it_was(factory, sap) -> None:
    seed(factory)

    assert sorted(i.sap_material_number for i in listing(factory).items) == ["OAR1", "STOCK1"]


# --- Stock item to OAR lists every recommended material, as the other toggles do --------------------------------------


def recommend_for_oar(session, run_id: int, material: str, *, category: str = "Recommended for OAR", plant: str = "1300") -> None:
    """One material-plant in a Min-Max -> OAR run's result (the Recommendations page's Convert to OAR list)."""
    session.add(ReverseRecommendation(
        run_id=run_id, sort_order=1, sap_material_number=material, sap_plant_code=plant, mrp_type="VB",
        category=category, reason="SPARSE", detail="d", decision_rule=1, issues_latest_12m=1, months_with_use_12m=1,
        issues_prior_12m=0, lifetime_months_with_use=1, lead_time_bucket="<90", minbe=D(20), mabst=D(40),
    ))


def raise_request(session, material: str, status: str, *, run_id: int, plant: str = "1300") -> None:
    session.add(ReverseConversionRequest(
        sap_material_number=material, sap_plant_code=plant, status=status, run_id=run_id, reason="SPARSE", detail="d",
        submitted_by="u",
    ))


def seed_run(factory) -> None:
    with factory() as session:
        session.add(ReverseRun(id=11, status="succeeded"))
        recommend_for_oar(session, 11, "NOREQ")  # recommended, nobody has raised it
        recommend_for_oar(session, 11, "INAPPR")  # raised, waiting on an approver
        recommend_for_oar(session, 11, "REJ")  # raised and rejected
        recommend_for_oar(session, 11, "NOTELIG", category="Not eligible")  # not recommended: never listed
        raise_request(session, "INAPPR", "PENDING_APPROVAL", run_id=11)
        raise_request(session, "REJ", "REJECTED", run_id=11)
        session.commit()
        add_stock_to_oar_request(session, "REV1")  # an older run's request, handed to SAP


def test_stock_item_to_oar_lists_every_recommended_material_not_only_those_handed_to_sap(factory, sap) -> None:
    seed_run(factory)

    page = listing(factory, "stock_to_oar")
    rows = {i.sap_material_number: i for i in page.items}

    assert sorted(rows) == ["INAPPR", "NOREQ", "REJ", "REV1"]
    assert page.total == 4
    assert all(row.recommendation_type == "STOCK_TO_OAR" and row.values is None for row in page.items)
    # Not handed to SAP: not started, and SAP is not read for them.
    for material in ("NOREQ", "INAPPR", "REJ"):
        assert rows[material].status == "UNKNOWN" and rows[material].pending and rows[material].approved_on is None
    assert rows["NOREQ"].detail == adoption_api.NOT_RAISED_DETAIL
    assert rows["INAPPR"].detail.startswith("Waiting for final approval and handover to SAP")
    assert rows["REJ"].detail.startswith("Rejected")
    assert sap.calls == [("REV1", "1300")]


def test_rows_with_a_request_come_first_and_the_rest_by_material(factory, sap) -> None:
    seed_run(factory)
    with factory() as session:
        recommend_for_oar(session, 11, "AAA")
        session.commit()

    order = [i.sap_material_number for i in listing(factory, "stock_to_oar").items]

    assert set(order[:3]) == {"INAPPR", "REJ", "REV1"}
    assert order[3:] == ["AAA", "NOREQ"]


def test_only_the_newest_succeeded_run_decides_what_is_recommended(factory, sap) -> None:
    with factory() as session:
        session.add_all([ReverseRun(id=1, status="succeeded"), ReverseRun(id=2, status="succeeded"), ReverseRun(id=3, status="failed")])
        recommend_for_oar(session, 1, "OLD")
        recommend_for_oar(session, 2, "NEW")
        recommend_for_oar(session, 3, "FAILED")
        session.commit()

    assert [i.sap_material_number for i in listing(factory, "stock_to_oar").items] == ["NEW"]
