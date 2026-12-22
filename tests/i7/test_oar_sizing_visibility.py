"""Phase 5: list visibility for own-usage rows, and the similar-material paths staying away from them.

In-memory SQLite with just the tables involved, the way ``test_oar_history_gate`` runs the list and the ledger.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i7 import recommendations as api
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.recommendations import oar_exclusions
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_features import DecliningDemandEvaluation
from app.models.i7_oar import OarDonorExclusion, OarTargetResult
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation
from app.models.i7_staging import StagedMaterial, StagedMaterialPlant

D = Decimal
BASE = datetime(2026, 12, 1, tzinfo=timezone.utc)
_n = {"n": 0}


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (I7ApprovalChainStep, Recommendation, ApprovalLedgerEntry, DecliningDemandEvaluation, StagedMaterial,
                  StagedMaterialPlant, OarTargetResult, OarDonorExclusion):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def rec(material="M1", *, status="NOT_EVALUABLE", history="NO_HISTORY", tier="NONE", method="oar_statistic",
        rop=None, criticality="CRITICAL", oar_run_id=None, eligibility="ELIGIBLE", **extra) -> Recommendation:
    _n["n"] += 1
    return Recommendation(
        recommendation_id=f"REC-OAR-{material}-1300", sap_material_number=material, sap_plant_code="1300",
        feature_run_id=1, forecast_run_id=None, inventory_run_id=None, oar_run_id=oar_run_id, policy_id="p", policy_version=1,
        formula_version="f", status=status, impact_status="X", is_oar=True, history_status=history, criticality=criticality,
        conversion_eligibility=eligibility, recommended_rop=rop, recommended_max_stock=None if rop is None else rop * 2,
        current_rop=D(3), current_max_stock=D(8), chain_index=0, adjustment_count=0, current_version=1,
        sizing_method_requested=method, sizing_method_used=method, sizing_history_tier=tier,
        generated_at=BASE + timedelta(minutes=_n["n"]), **extra,
    )


# --- visibility -------------------------------------------------------------------------------------------------------


def listed(db):
    response = api.list_recommendations(
        session=db, page=1, page_size=50, sort="generated_at", sort_desc=True, status=None, plant=None, material=None,
        demand_class=None, is_oar=None, confidence=None, criticality=None, generated_from=None, generated_to=None,
        demand_type=None, search=None, criticality_level=None, status_group=None, risk=None,
    )
    return {item.material for item in response.items}


def test_own_usage_rows_are_listed_by_their_tier_not_by_the_similarity_history_rule(db):
    for row in (
        rec("SPARSE_SIZED", status="READY_FOR_REVIEW", history="COLD_START", tier="SPARSE", rop=D(2)),  # COLD_START, but sized
        rec("CRITICAL_NONE", history="NO_HISTORY", tier="NONE"),  # an ELIGIBLE critical part with no history: listed as NOT_EVALUABLE
        rec("MISSING", history="MISSING_DATA", tier="MISSING_DATA"),  # a data problem to show
        rec("RICH", status="READY_FOR_REVIEW", history="SUFFICIENT", tier="RICH", rop=D(5)),
        # NOT_ELIGIBLE with no usable history: nothing to show or do, hidden until the history grows
        rec("NEW_NORMAL", history="COLD_START", tier="TOO_NEW", criticality="NORMAL", eligibility="NOT_ELIGIBLE"),
        rec("NONE_NORMAL", history="NO_HISTORY", tier="NONE", criticality="NORMAL", eligibility="NOT_ELIGIBLE"),
        rec("NEW_NORMAL_COLD", history="COLD_START", tier="NONE", criticality="NORMAL", eligibility="NOT_ELIGIBLE"),
        # ELIGIBLE is always listed, even when it cannot be sized (NOT_EVALUABLE with its reason)
        rec("ELIGIBLE_NEW", history="COLD_START", tier="TOO_NEW", criticality="NORMAL", eligibility="ELIGIBLE"),
        rec("ELIGIBLE_NONE", history="NO_HISTORY", tier="NONE", criticality="NORMAL", eligibility="ELIGIBLE"),
        rec("UNKNOWN_NEW", history="COLD_START", tier="TOO_NEW", criticality="NORMAL", eligibility="UNKNOWN"),
    ):
        db.add(row)
    db.commit()
    assert listed(db) == {"SPARSE_SIZED", "CRITICAL_NONE", "MISSING", "RICH", "ELIGIBLE_NEW", "ELIGIBLE_NONE", "UNKNOWN_NEW"}


def test_the_similarity_rule_is_untouched_for_rows_with_no_method_or_the_similarity_method(db):
    for row in (
        rec("OLD_COLD", history="COLD_START", tier=None, method=None),  # stored before the methods existed
        rec("SIM_COLD", history="COLD_START", tier=None, method="similarity"),
        rec("OLD_NOHIST", history="NO_HISTORY", tier=None, method=None),
        rec("OLD_SUFFICIENT", status="READY_FOR_REVIEW", history="SUFFICIENT", tier=None, method=None, rop=D(2)),
    ):
        db.add(row)
    db.commit()
    assert listed(db) == {"OLD_NOHIST", "OLD_SUFFICIENT"}


def test_a_row_in_the_workflow_is_always_listed(db):
    db.add(rec("HELD", status="PENDING_APPROVAL", history="COLD_START", tier="TOO_NEW", criticality="NORMAL", rop=D(1)))
    db.commit()
    assert listed(db) == {"HELD"}


# --- the similar-material paths keep away from own-usage rows ----------------------------------------------------------


def test_removing_a_similar_material_is_refused_for_an_own_usage_row(db):
    row = rec("OWN", status="READY_FOR_REVIEW", history="SUFFICIENT", tier="RICH", rop=D(5), oar_run_id=7)
    similarity = rec("SIM", status="READY_FOR_REVIEW", history="SUFFICIENT", tier=None, method="similarity", rop=D(5), oar_run_id=7)
    old = rec("OLD", status="READY_FOR_REVIEW", history="SUFFICIENT", tier=None, method=None, rop=D(5), oar_run_id=7)
    assert "own usage" in oar_exclusions.edit_block_reason(row)
    assert oar_exclusions.edit_block_reason(similarity) is None and oar_exclusions.edit_block_reason(old) is None
    with pytest.raises(oar_exclusions.OarExclusionError) as refused:
        oar_exclusions._require_editable(row)
    assert (refused.value.status_code, refused.value.code) == (409, "NOT_AN_OAR_RECOMMENDATION")
    oar_exclusions._require_editable(similarity)  # does not raise


def test_a_recalculated_target_never_rebuilds_an_own_usage_row(db, monkeypatch):
    own = rec("OWN", status="READY_FOR_REVIEW", history="SUFFICIENT", tier="RICH", rop=D(5), oar_run_id=7)
    sim = rec("SIM", status="READY_FOR_REVIEW", history="SUFFICIENT", tier=None, method="similarity", rop=D(5), oar_run_id=7)
    for row in (own, sim):
        db.add(row)
        db.add(OarTargetResult(oar_run_id=7, sap_material_number=row.sap_material_number, sap_plant_code="1300", status="SUCCESS",
                               confidence="HIGH", estimate_status="SUCCESS", neighbour_count=5, rop=9, max_stock=20))
        db.add(OarDonorExclusion(sap_material_number=row.sap_material_number, sap_plant_code="1300", donor_material="D", donor_plant="1300",
                                 created_by="alice"))
    db.commit()
    rebuilt = []
    monkeypatch.setattr(oar_exclusions, "refresh_recommendation", lambda session, row, policy, **kw: rebuilt.append(row.sap_material_number))
    count = oar_exclusions.sync_recommendations(db, 7, PolicyDocument())
    assert rebuilt == ["SIM"] and count == 1  # the similarity row is brought in line; the own-usage row is left exactly as it was
