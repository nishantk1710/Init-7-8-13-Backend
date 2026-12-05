"""The Adoption Tracking page's toggle -- OAR to Stock item, Stock item to OAR, Stock item -- as the list's ``type``
filter (GET /recommendations/adoption?type=...)."""

from __future__ import annotations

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
