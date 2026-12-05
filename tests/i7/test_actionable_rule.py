"""The actionable rule (``recommendations._actionable``): what the Stock item list shows and what SAP adoption
tracks. Safety stock is not recommended, so a change to it alone is not actionable; every reorder point or max stock
change still is."""

from decimal import Decimal as D

import pytest
from sqlalchemy import MetaData, create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i7.recommendations import _actionable
from app.models.i7_recommendation import Recommendation


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    metadata = MetaData()
    Recommendation.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def add(session, name, *, rop=(5, 5), max_stock=(8, 8), safety=(None, None), is_oar=False, eligibility=None):
    """(current, recommended) pairs."""
    session.add(Recommendation(
        recommendation_id=name, sap_material_number=name, sap_plant_code="1300", feature_run_id=1, forecast_run_id=1,
        inventory_run_id=1, oar_run_id=1, policy_id="p", policy_version=1, formula_version="f", status="READY_FOR_REVIEW",
        impact_status="X", is_oar=is_oar, conversion_eligibility=eligibility,
        current_rop=rop[0], recommended_rop=rop[1], current_max_stock=max_stock[0], recommended_max_stock=max_stock[1],
        current_safety_stock=safety[0], recommended_safety_stock=safety[1],
    ))
    session.commit()


def actionable(session):
    return set(session.scalars(select(Recommendation.recommendation_id).where(_actionable())))


def test_a_safety_stock_only_change_is_not_actionable(session):
    add(session, "SS_ONLY", safety=(D(1), D(4)))
    assert actionable(session) == set()


def test_rop_and_max_changes_stay_actionable_with_or_without_a_safety_stock_change(session):
    add(session, "ROP", rop=(5, 10))
    add(session, "MAX", max_stock=(8, 15))
    add(session, "ROP_AND_SS", rop=(5, 10), safety=(D(1), D(4)))
    add(session, "BLANK_IN_SAP", rop=(None, 10))  # a value SAP leaves blank is a change
    add(session, "UNCHANGED", rop=(5, 5), max_stock=(8, 8))

    assert actionable(session) == {"ROP", "MAX", "ROP_AND_SS", "BLANK_IN_SAP"}


def test_an_eligible_oar_needs_a_rop_or_max_value_not_just_a_safety_stock(session):
    add(session, "OAR_ROP", rop=(None, 10), is_oar=True, eligibility="ELIGIBLE")
    add(session, "OAR_SS_ONLY", rop=(None, None), max_stock=(None, None), safety=(None, D(4)), is_oar=True, eligibility="ELIGIBLE")

    assert actionable(session) == {"OAR_ROP"}
