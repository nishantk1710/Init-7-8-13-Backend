"""Value change on the Adoption Tracking page: system recommended vs adopted in SAP, kept apart.

Value change = unit price x (SAP at generation - value): positive releases working capital, negative ties more up --
the same rule and sign as the Recommendations page. SQLite with the tables the endpoints read; SAP's current MARC
values are the daily-check suite's fake.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import MetaData, create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.i7 import adoption as adoption_api
from app.initiatives.i7.adoption_tracking import value_change as vc
from app.models.i7_recommendation import (
    ApprovalLedgerEntry,
    Recommendation,
    RecommendationVersion,
    SapAdoptionCheck,
    SapAdoptionResult,
)
from app.models.i7_reverse import ReverseApprovalLedger, ReverseConversionRequest, ReverseRecommendation
from app.models.i7_staging import StagedMaterial, StagedMaterialPlant
from app.models.ingestion import ODataRefreshCompletion
from tests.i7.test_adoption_daily_check import add_recommendation, sap  # noqa: F401 -- the fixture is used by name

PRICE = D("100")


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (
        Recommendation, RecommendationVersion, SapAdoptionResult, ApprovalLedgerEntry, SapAdoptionCheck,
        ODataRefreshCompletion, StagedMaterial, StagedMaterialPlant, ReverseConversionRequest, ReverseApprovalLedger,
        ReverseRecommendation,
    ):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def priced_recommendation(factory, **kwargs) -> Recommendation:
    """Baseline ROP 5 / max 8, approved 10 / 15 (by default), price 100 ZAR, description in staging."""
    with factory() as session:
        rid = add_recommendation(session, **kwargs)
        row = session.execute(select(Recommendation).where(Recommendation.recommendation_id == rid)).scalar_one()
        row.unit_price = PRICE
        staged = session.execute(select(StagedMaterialPlant)).scalars().first()
        staged.unit_price, staged.currency = PRICE, "ZAR"
        session.add(StagedMaterial(sap_material_number=row.sap_material_number, description="Bearing, ball 6205-2RS",
                                   staging_run_id=1, source_table="n_makt"))
        session.commit()
        return row


def adjust(factory, rid: str, *, generated_rop, generated_max, approved_rop, approved_max) -> None:
    """An approver adjusted the row: the generated values go to a snapshot, the approved ones onto the row."""
    with factory() as session:
        row = session.execute(select(Recommendation).where(Recommendation.recommendation_id == rid)).scalar_one()
        session.add(RecommendationVersion(
            recommendation_id=rid, version=1, recommended_rop=D(generated_rop), recommended_max_stock=D(generated_max),
            reason="adjusted", changed_by="u", created_at=datetime(2026, 10, 5, tzinfo=timezone.utc),
        ))
        row.recommended_rop, row.recommended_max_stock = D(approved_rop), D(approved_max)
        session.commit()


def list_values(factory):
    with factory() as session:
        response = adoption_api.list_adoption(session=session)
    assert response.total == 1
    return response.items[0]


# --- the figure itself ---------------------------------------------------------------------------------------------


def test_value_change_is_price_times_before_minus_after():
    assert vc.value_change(PRICE, D(10), D(5)) == D(500)  # lowered: capital released
    assert vc.value_change(PRICE, D(5), D(10)) == D(-500)  # raised: more tied up
    assert vc.value_change(PRICE, D(5), D(5)) == D(0)


@pytest.mark.parametrize("missing", ["price", "before", "after"])
def test_value_change_is_none_never_zero_when_anything_is_missing(missing):
    args = {"price": PRICE, "before": D(5), "after": D(10)}
    args[missing] = None
    assert vc.value_change(args["price"], args["before"], args["after"]) is None


# --- the list endpoint ---------------------------------------------------------------------------------------------


def test_recommended_and_sap_adopted_value_changes_are_kept_apart(factory, sap):
    priced_recommendation(factory)
    sap.set(rop=6, max_stock=8)  # SAP moved ROP 5 -> 6 (partial), left max alone

    item = list_values(factory)
    values = item.values

    assert item.status in ("PARTIALLY_ADOPTED", "UNKNOWN")  # read on a page: the best status needs the nightly check
    assert item.description == "Bearing, ball 6205-2RS"
    assert (values.before.rop, values.before.max_stock) == (D(5), D(8))
    assert (values.system_recommended.rop, values.system_recommended.max_stock) == (D(10), D(15))
    assert values.system_recommended.rop_value_change == D(-500)  # 100 x (5 - 10)
    assert values.system_recommended.max_stock_value_change == D(-700)  # 100 x (8 - 15)
    assert (values.sap_now.rop, values.sap_now.max_stock) == (D(6), D(8))
    assert values.sap_now.rop_value_change == D(-100)  # 100 x (5 - 6)
    assert values.sap_now.max_stock_value_change == D(0)
    assert values.currency == "ZAR" and values.unit_price == PRICE
    assert values.adjusted is False


def test_an_adjusted_recommendation_shows_the_generated_values_as_system_recommended(factory, sap):
    row = priced_recommendation(factory)
    adjust(factory, row.recommendation_id, generated_rop=12, generated_max=20, approved_rop=10, approved_max=15)
    sap.set(rop=10, max_stock=15)

    values = list_values(factory).values

    assert values.adjusted is True
    assert (values.system_recommended.rop, values.system_recommended.max_stock) == (D(12), D(20))
    assert values.system_recommended.rop_value_change == D(-700)
    assert (values.approved.rop, values.approved.max_stock) == (D(10), D(15))
    assert values.sap_now.rop_value_change == D(-500)


def test_a_snapshot_from_an_earlier_run_of_the_same_material_plant_is_ignored(factory, sap):
    """The recommendation id is shared by regenerated rows; a snapshot older than the row is an earlier row's."""
    row = priced_recommendation(factory)
    with factory() as session:
        session.add(RecommendationVersion(
            recommendation_id=row.recommendation_id, version=1, recommended_rop=D(99), recommended_max_stock=D(99),
            reason="old", changed_by="u", created_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        ))
        session.commit()
    sap.set(rop=5, max_stock=8)

    values = list_values(factory).values

    assert values.adjusted is False
    assert values.system_recommended.rop == D(10)


def test_before_the_hand_over_sap_is_not_read_and_has_no_value_change(factory, sap):
    priced_recommendation(factory, status="PENDING_APPROVAL", handed_off=None)

    values = list_values(factory).values

    assert values.sap_now is None
    assert values.system_recommended.rop_value_change == D(-500)
    assert sap.calls == []


def test_no_price_gives_no_figures_not_zero(factory, sap):
    row = priced_recommendation(factory)
    with factory() as session:
        session.get(Recommendation, row.id).unit_price = None
        session.commit()
    sap.set(rop=10, max_stock=15)

    values = list_values(factory).values

    assert values.sap_now.rop_value_change is None and values.system_recommended.rop_value_change is None
    assert values.currency is None


def test_the_detail_endpoint_carries_the_same_values(factory, sap):
    row = priced_recommendation(factory)
    sap.set(rop=10, max_stock=12)

    with factory() as session:
        detail = adoption_api.get_adoption(row.recommendation_id, session=session)

    assert detail.values.sap_now.rop_value_change == D(-500)
    assert detail.values.sap_now.max_stock_value_change == D(-400)
    assert detail.values.system_recommended.max_stock_value_change == D(-700)


def test_each_field_says_whether_it_moved_towards_the_recommendation(factory, sap):
    priced_recommendation(factory)
    sap.set(rop=6, max_stock=4)  # ROP up towards 10; max down, the wrong way

    fields = {f.key: f for f in list_values(factory).fields}

    assert (fields["reorder_point"].matched, fields["reorder_point"].toward) == (False, True)
    assert fields["reorder_point"].direction == "up"
    assert (fields["maximum_stock"].matched, fields["maximum_stock"].toward) == (False, False)


def test_each_row_names_its_recommendation_type(factory, sap):
    priced_recommendation(factory)
    priced_recommendation(factory, material="M2", is_oar=True, eligibility="ELIGIBLE", current_rop=0, current_max=0)
    sap.set(rop=10, max_stock=15)

    with factory() as session:
        items = adoption_api.list_adoption(session=session).items

    assert {i.sap_material_number: i.recommendation_type for i in items} == {"M1": "STOCK_ITEM", "M2": "OAR_TO_STOCK"}
