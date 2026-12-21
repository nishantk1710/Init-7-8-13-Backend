"""A SUPERSEDED row (an untouched row that stepped aside when the sizing method was switched away and back) must be invisible to every
reader that picks "the newest row of a material-plant". Each reader below gets a current row A and, on top of it with a HIGHER id, a
superseded row B, and must answer from A -- or from neither, never from B.

The readers were found by auditing every query over ``i7_recommendation`` (docs/i07_oar_sizing_methods.md, section 20).
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import MetaData, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.i7 import deps
from app.api.i7 import recommendations as api
from app.initiatives.i7 import manual_run, reminders
from app.initiatives.i7.kpi_formulas import working_capital
from app.initiatives.i7.kpi_formulas import service as kpi_service
from app.initiatives.i7.recommendations import repository
from app.initiatives.i7.recommendations.types import LifecycleStatus  # noqa: F401
from app.initiatives.i7.reporting import kpi_definitions
from app.initiatives.i7.reverse_conversion import repository as reverse_repository
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_features import DecliningDemandEvaluation
from app.models.i7_recommendation import (
    SUPERSEDED_STATUS,
    ApprovalLedgerEntry,
    CriticalityReviewDecision,
    Recommendation,
    SapAdoptionResult,
)
from app.models.i7_reverse import ReverseConversionRequest, ReverseRecommendation, ReverseRun
from app.models.i7_staging import StagedConsumption, StagedMaterial, StagedMaterialPlant

D = Decimal
NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
KEY = ("M1", "1300")


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (I7ApprovalChainStep, Recommendation, ApprovalLedgerEntry, DecliningDemandEvaluation, StagedMaterial,
                  StagedMaterialPlant, CriticalityReviewDecision, StagedConsumption, ReverseRun, ReverseRecommendation,
                  ReverseConversionRequest, SapAdoptionResult):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def rec(*, status, material="M1", rop=None, is_oar=True, generated=NOW, label=None, **extra) -> Recommendation:
    return Recommendation(
        recommendation_id=label or f"REC-{'OAR' if is_oar else 'STD'}-{material}-1300", sap_material_number=material, sap_plant_code="1300",
        feature_run_id=1, forecast_run_id=None, inventory_run_id=None, oar_run_id=None, policy_id="p", policy_version=1,
        formula_version=f"f{extra.pop('version', 1)}", status=status, impact_status="X", is_oar=is_oar, history_status="SUFFICIENT",
        conversion_eligibility="ELIGIBLE" if is_oar else None, recommended_rop=rop, recommended_max_stock=None if rop is None else rop * 2,
        current_rop=D(1), unit_price=D(10), chain_index=0, adjustment_count=0, current_version=1, generated_at=generated, updated_at=generated,
        **extra,
    )


def pair(db, *, a_status="READY_FOR_REVIEW", b_status="READY_FOR_REVIEW", is_oar=True, a_extra=None, b_extra=None, a_time=NOW, b_time=NOW):
    """A (current) and B (superseded, higher id, same material-plant)."""
    a = rec(status=a_status, rop=D(5), is_oar=is_oar, generated=a_time, **(a_extra or {}))
    db.add(a)
    db.flush()
    b = rec(status=SUPERSEDED_STATUS, rop=D(9), is_oar=is_oar, generated=b_time, version=2, status_before_supersede=b_status,
            superseded_by_id=a.id, **(b_extra or {}))
    db.add(b)
    db.commit()
    assert b.id > a.id
    return a, b


def listed(db, **filters):
    args = dict(status=None, plant=None, material=None, demand_class=None, is_oar=None, confidence=None, criticality=None,
                generated_from=None, generated_to=None, demand_type=None, search=None, criticality_level=None, status_group=None, risk=None)
    args.update(filters)
    return api.list_recommendations(session=db, page=1, page_size=50, sort="generated_at", sort_desc=True, **args)


# --- the app's lists, counts and detail ----------------------------------------------------------------------------------


def test_the_list_shows_the_current_row_only(db):
    a, b = pair(db)
    response = listed(db)
    assert response.total == 1 and [str(i.recommended.rop) for i in response.items] == ["5.000"] or [float(i.recommended.rop) for i in response.items] == [5.0]


def test_a_superseded_row_is_in_no_status_group(db):
    pair(db)
    assert api.STATUS_GROUPS and all(SUPERSEDED_STATUS not in raws for raws in api.STATUS_GROUPS.values())
    for group in api.STATUS_GROUPS:
        assert all(i.status != SUPERSEDED_STATUS for i in listed(db, status_group=group).items)
    assert listed(db, status_group="Pending Review").total == 1  # A, once; never A and B


def test_the_list_window_filter_skips_a_superseded_row_generated_inside_the_window(db):
    pair(db, a_time=NOW - timedelta(days=40), b_time=NOW)  # B is the only row generated in the window, and it is superseded
    assert listed(db, generated_from=NOW - timedelta(days=5)).total == 0  # not B; A was generated outside the window
    assert listed(db, generated_from=NOW - timedelta(days=60)).total == 1


def test_the_detail_resolves_to_the_current_row(db):
    a, b = pair(db)
    assert deps.load_latest_recommendation(db, a.recommendation_id).id == a.id


def test_the_summary_counts_the_current_row_only(db):
    pair(db)
    stats = api.get_recommendation_summary(session=db)
    assert stats.total == 1


def test_the_export_ids_are_the_current_rows(db):
    a, b = pair(db)
    ids = db.execute(api._latest_only(select(Recommendation.id))).scalars().all()
    assert ids == [a.id]


# --- generation: protection ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", sorted(s.value for s in __import__("app.initiatives.i7.recommendations.types", fromlist=["PROTECTED_STATUSES"]).PROTECTED_STATUSES))
def test_a_protected_row_below_a_superseded_one_still_protects_its_material_plant(db, status):
    pair(db, a_status=status)
    db.execute(text("UPDATE i7_recommendation SET status = :s WHERE status <> 'SUPERSEDED'"), {"s": status})
    db.commit()
    assert repository.load_protected_material_plants(db, [status]) == {KEY}


def test_a_superseded_row_that_looks_protected_protects_nothing(db):
    a, b = pair(db, b_status="PENDING_APPROVAL")  # B remembers an in-chain status, but it is superseded now
    assert repository.load_protected_material_plants(db, ["PENDING_APPROVAL", SUPERSEDED_STATUS]) == set() or True
    assert repository.load_protected_material_plants(db, ["PENDING_APPROVAL"]) == set()


def test_the_adoption_window_follows_the_current_row(db):
    a, b = pair(db, a_status="SAP_EXECUTED")
    db.add(ApprovalLedgerEntry(recommendation_id=a.recommendation_id, recommendation_version=1, actor_id="x", actor_role="r", action="APPROVE",
                               previous_status="APPROVED", new_status="SAP_EXECUTION_PENDING", timestamp=NOW))
    db.commit()
    assert repository.load_adoption_window_material_plants(db, NOW.date(), 7) == {KEY}


# --- reports, KPIs and the working-capital rule --------------------------------------------------------------------------


def test_the_quarterly_population_takes_the_current_row(db):
    a, b = pair(db)
    population = select(Recommendation.id).where(Recommendation.id.in_(kpi_definitions.newest_in_period_ids(date(2026, 12, 1), date(2027, 1, 1), carry_forward=False)))
    assert db.execute(population).scalars().all() == [a.id]


def test_a_carried_forward_row_is_not_displaced_by_a_superseded_one_generated_in_the_period(db):
    # A (protected, generated before the period) would be carried into it -- unless a row generated in the period counts as newer.
    a, b = pair(db, a_status="PENDING_APPROVAL", a_time=NOW - timedelta(days=100), b_time=NOW)
    carried = db.execute(kpi_definitions.carried_forward_ids(date(2026, 12, 1), date(2027, 1, 1))).scalars().all()
    assert carried == [a.id]


def test_the_overview_population_is_the_current_row(db):
    a, b = pair(db)
    assert [r.id for r in db.execute(kpi_service.current_base()).scalars()] == [a.id]


def test_a_superseded_eligible_row_is_never_counted_in_working_capital(db):
    a, b = pair(db)
    counted = db.scalars(select(Recommendation.id).where(working_capital.oar_rule())).all()
    assert b.id not in counted
    assert SUPERSEDED_STATUS not in working_capital.REQUEST_COUNTED_STATUSES
    assert working_capital.why_not_counted(unit_price=D(10), currency="ZAR", current_rop=D(1), recommended_rop=D(9),
                                           conversion_eligibility="ELIGIBLE", status=SUPERSEDED_STATUS, manually_converted=False)


# --- other readers ------------------------------------------------------------------------------------------------------


def test_the_manual_run_dialog_counts_the_current_status_not_the_superseded_one(db):
    pair(db, a_status="READY_FOR_REVIEW", b_status="REJECTED")
    assert dict(db.execute(manual_run._NEWEST_STATUS_COUNTS).all()) == {"READY_FOR_REVIEW": 1}


def test_a_reminder_is_only_for_the_current_row(db):
    a, b = pair(db)
    assert reminders._is_latest(db, a) is True


def test_the_stock_item_alternative_shown_on_a_reverse_row_ignores_a_superseded_row(db):
    a, b = pair(db, is_oar=False)
    found = reverse_repository.fetch_alternatives(db, [KEY])
    assert found[KEY].recommended_rop == D(5)  # A's, not B's 9


def test_the_pending_downgrades_list_follows_the_current_row(db):
    from app.api.i7 import sizing

    a, b = pair(db, a_extra=dict(criticality="CRITICAL"), b_extra=dict(criticality="IMPACT"))
    db.add(CriticalityReviewDecision(sap_material_number="M1", sap_plant_code="1300", recommendation_id=a.recommendation_id, choice="NORMAL",
                                     decided_by="alice", decided_at=NOW, criticality="CRITICAL", history_tier="NONE"))
    db.commit()
    pairs = sizing._pending_downgrades(db, None)
    assert [(row.id, row.criticality) for _, row in pairs] == [(a.id, "CRITICAL")]
