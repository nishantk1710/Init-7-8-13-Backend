"""OAR history gate: only SUFFICIENT-history OAR material-plants get a recommended SS / ROP / Max, and the application
lists COLD_START rows never, NO_HISTORY rows always.

Three decisions that must stay independent are pinned apart here:

* the recommendation  -- ``builder.build_oar_recommendation`` / ``deferred_recommendation`` / ``blend_path``;
* the conversion verdict -- ``recommendations.conversion`` (unchanged by this work);
* visibility in the application -- ``api.i7.recommendations.history_visible``.

No database except an in-memory SQLite for the list and the ledger, the same way the other list tests run.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i7 import adoption as adoption_api
from app.api.i7 import recommendations as api
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import current_conversion_trigger_policy
from app.initiatives.i7.recommendations import blend_path, builder, ledger
from app.initiatives.i7.recommendations.conversion import evaluate as evaluate_conversion
from app.initiatives.i7.recommendations.types import (
    HISTORY_STATUS_UNKNOWN,
    INCOMPLETE_HISTORY_WINDOW,
    INSUFFICIENT_HISTORY,
    ConversionEligibility,
    LifecycleStatus,
    WorkflowError,
    recommendation_formula_version_for,
)
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_features import DecliningDemandEvaluation
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation
from app.models.i7_staging import StagedMaterial, StagedMaterialPlant

GATED = PolicyDocument()  # the switch defaults to on
UNGATED = PolicyDocument(oar_require_sufficient_history=False)


def oar_row(history_status: str | None = "SUFFICIENT", **overrides) -> SimpleNamespace:
    """A joined Phase 3 / Phase 6 row whose similarity estimate succeeded -- so any value that is missing on the
    built recommendation was removed by the gate, not by an upstream failure."""
    defaults = dict(
        sap_material_number="4000000001", sap_plant_code="1300", history_status=history_status, criticality="NORMAL",
        non_zero_periods=2, consumption_count_12m=8, demand_class="UNCLASSIFIED", oar_scope="IN_SCOPE",
        feature_run_id=1, oar_run_id=7, status="SUCCESS", confidence="HIGH", candidates_considered=400,
        eligible_candidates=40, neighbour_count=5, best_similarity=Decimal("0.91"), estimate_status="SUCCESS",
        oar_safety_stock=Decimal(2), oar_rop=Decimal(12), oar_max_stock=Decimal(30),
        current_safety_stock=Decimal(0), current_reorder_point=Decimal(0), current_maximum_stock=Decimal(0),
        unit_price=Decimal("100"), lead_time_days=Decimal(14), planned_delivery_time_days=14,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def assert_no_values(built):
    assert built.status is LifecycleStatus.NOT_EVALUABLE
    assert built.recommended_safety_stock is None
    assert built.recommended_rop is None
    assert built.recommended_max_stock is None
    # nothing donor-derived is left on the row to be shown as something to act on
    assert built.oar_run_id is None
    assert built.oar_neighbour_count is None
    assert built.oar_best_similarity is None
    assert built.confidence is None
    assert built.max_stock_strategy is None
    assert built.safety_stock_method is None
    assert not any(label in {"safety_stock", "rop", "max_stock", "similarity_rop"} for label, _ in built.calculation_trace)


# --- Recommendation generation ---------------------------------------------------------------------------------------


def test_sufficient_history_still_gets_its_similarity_values():
    built = builder.build_oar_recommendation(oar_row("SUFFICIENT"), GATED)
    assert built.status is LifecycleStatus.READY_FOR_REVIEW
    assert (built.recommended_safety_stock, built.recommended_rop, built.recommended_max_stock) == (
        Decimal(2), Decimal(12), Decimal(30),
    )
    assert built.blocking_reason is None


def test_cold_start_gets_no_values_even_though_similarity_succeeded():
    built = builder.build_oar_recommendation(oar_row("COLD_START"), GATED)
    assert_no_values(built)
    assert built.blocking_reason == INSUFFICIENT_HISTORY


def test_no_history_gets_no_values_even_though_similarity_succeeded():
    built = builder.build_oar_recommendation(oar_row("NO_HISTORY", consumption_count_12m=None, criticality="NORMAL"), GATED)
    assert_no_values(built)
    assert built.blocking_reason == INSUFFICIENT_HISTORY


@pytest.mark.parametrize("missing", [None, "", "  "])
def test_missing_history_status_fails_closed(missing):
    built = builder.build_oar_recommendation(oar_row(missing), GATED)
    assert_no_values(built)
    assert built.blocking_reason == HISTORY_STATUS_UNKNOWN


def test_an_unrecognised_history_status_is_not_assumed_sufficient():
    built = builder.build_oar_recommendation(oar_row("SOMETHING_NEW"), GATED)
    assert_no_values(built)
    assert built.blocking_reason == INSUFFICIENT_HISTORY


def test_deferred_recommendation_respects_the_gate_and_says_why():
    row = SimpleNamespace(
        sap_material_number="4000000002", sap_plant_code="1300", history_status="COLD_START", criticality="CRITICAL",
        feature_run_id=1, unit_price=None,
    )
    built = builder.deferred_recommendation(row, GATED)
    assert_no_values(built)
    assert built.blocking_reason == INSUFFICIENT_HISTORY  # not "no OAR run"
    assert built.is_oar is True


def test_deferred_recommendation_without_history_is_unknown_not_sufficient():
    row = SimpleNamespace(
        sap_material_number="4000000003", sap_plant_code="1300", history_status=None, criticality=None,
        feature_run_id=1, unit_price=None,
    )
    assert builder.deferred_recommendation(row, GATED).blocking_reason == HISTORY_STATUS_UNKNOWN


def test_deferred_recommendation_for_sufficient_history_is_unchanged():
    row = SimpleNamespace(
        sap_material_number="4000000004", sap_plant_code="1300", history_status="SUFFICIENT", criticality=None,
        feature_run_id=1, unit_price=None,
    )
    built = builder.deferred_recommendation(row, GATED)
    assert built.blocking_reason == "no OAR similarity run has evaluated this material yet"


def test_explanations_use_the_agreed_wording():
    no_history = builder.build_oar_recommendation(oar_row("NO_HISTORY", consumption_count_12m=0), GATED)
    cold = builder.build_oar_recommendation(oar_row("COLD_START"), GATED)
    assert no_history.factors[0].detail == (
        "This material has no consumption history. OAR stock recommendations cannot be generated."
    )
    assert cold.factors[0].detail == (
        "This material does not have sufficient consumption history. OAR stock recommendations are not generated."
    )


# --- The switch ------------------------------------------------------------------------------------------------------


def test_switch_off_restores_the_earlier_behaviour_for_every_history():
    for history in ("COLD_START", "NO_HISTORY", None):
        built = builder.build_oar_recommendation(oar_row(history), UNGATED)
        assert built.status is LifecycleStatus.READY_FOR_REVIEW
        assert built.recommended_rop == Decimal(12)


def test_the_gate_re_keys_oar_rows_only_so_an_old_row_is_never_reused():
    assert recommendation_formula_version_for(True, GATED) != recommendation_formula_version_for(True, UNGATED)
    assert recommendation_formula_version_for(True, GATED).endswith("+oar-hist-gate")
    assert recommendation_formula_version_for(False, GATED) == recommendation_formula_version_for(False, UNGATED)
    assert len(recommendation_formula_version_for(True, GATED)) <= 64


# --- Conversion eligibility is untouched -----------------------------------------------------------------------------

RULE = current_conversion_trigger_policy()


def verdict(count, criticality, scope="IN_SCOPE"):
    return evaluate_conversion(count, criticality, RULE, scope)


def test_cold_start_with_more_than_four_issues_is_still_eligible_and_not_recommended():
    assert verdict(8, "NORMAL").eligibility is ConversionEligibility.ELIGIBLE
    built = builder.build_oar_recommendation(oar_row("COLD_START", consumption_count_12m=8, criticality="NORMAL"), GATED)
    assert built.conversion.eligibility is ConversionEligibility.ELIGIBLE  # the verdict survives ...
    assert built.recommended_rop is None  # ... without a recommendation behind it


def test_cold_start_normal_with_four_or_fewer_issues_stays_not_eligible():
    assert verdict(4, "NORMAL").eligibility is ConversionEligibility.NOT_ELIGIBLE
    built = builder.build_oar_recommendation(oar_row("COLD_START", consumption_count_12m=4, criticality="NORMAL"), GATED)
    assert built.conversion.eligibility is ConversionEligibility.NOT_ELIGIBLE


@pytest.mark.parametrize("tier", ["CRITICAL", "IMPACT", "INSURANCE"])
def test_no_history_eligible_through_criticality_is_still_eligible_and_gets_similarity_values(tier):
    assert verdict(None, tier).eligibility is ConversionEligibility.ELIGIBLE
    built = builder.build_oar_recommendation(oar_row("NO_HISTORY", consumption_count_12m=0, criticality=tier), GATED)
    assert built.conversion.eligibility is ConversionEligibility.ELIGIBLE
    assert built.status is LifecycleStatus.READY_FOR_REVIEW
    assert (built.recommended_rop, built.recommended_max_stock) == (Decimal(12), Decimal(30))
    assert built.blocking_reason is None


def test_no_history_eligible_but_similarity_failed_is_not_evaluable_for_that_reason():
    built = builder.build_oar_recommendation(
        oar_row("NO_HISTORY", consumption_count_12m=0, criticality="CRITICAL", estimate_status="NOT_EVALUABLE_INSUFFICIENT_NEIGHBOURS",
                neighbour_count=1, oar_safety_stock=None, oar_rop=None, oar_max_stock=None),
        GATED,
    )
    assert built.status is LifecycleStatus.NOT_EVALUABLE
    assert built.recommended_rop is None
    assert built.blocking_reason == "NOT_EVALUABLE_INSUFFICIENT_NEIGHBOURS"


@pytest.mark.parametrize("tier", ["NORMAL", "OBSOLETE", None])
def test_no_history_not_eligible_or_unknown_gets_no_values(tier):
    built = builder.build_oar_recommendation(oar_row("NO_HISTORY", consumption_count_12m=0, criticality=tier), GATED)
    assert_no_values(built)
    assert built.blocking_reason == INSUFFICIENT_HISTORY


@pytest.mark.parametrize("tier", ["CRITICAL", "IMPACT", "INSURANCE"])
def test_cold_start_gets_no_values_even_when_critical(tier):
    built = builder.build_oar_recommendation(oar_row("COLD_START", consumption_count_12m=9, criticality=tier), GATED)
    assert_no_values(built)
    assert built.conversion.eligibility is ConversionEligibility.ELIGIBLE


def test_obsolete_still_blocks_conversion():
    assert verdict(50, "OBSOLETE").eligibility is ConversionEligibility.NOT_ELIGIBLE


def test_unknown_inputs_keep_the_three_valued_answer():
    assert verdict(None, None).eligibility is ConversionEligibility.UNKNOWN


def test_conversion_module_knows_nothing_about_history():
    import inspect

    assert "history" not in inspect.signature(evaluate_conversion).parameters


def test_a_deferred_cold_start_row_carries_its_verdict_without_values():
    row = SimpleNamespace(
        sap_material_number="4000000005", sap_plant_code="1300", history_status="COLD_START", criticality="CRITICAL",
        feature_run_id=1, unit_price=None, oar_scope="IN_SCOPE", consumption_count_12m=9,
    )
    built = builder.deferred_recommendation(row, GATED)
    assert built.conversion.eligibility is ConversionEligibility.ELIGIBLE
    assert built.recommended_rop is None


def test_a_deferred_eligible_no_history_row_is_waiting_for_the_similarity_run_not_blocked_by_history():
    row = SimpleNamespace(
        sap_material_number="4000000006", sap_plant_code="1300", history_status="NO_HISTORY", criticality="CRITICAL",
        feature_run_id=1, unit_price=None, oar_scope="IN_SCOPE", consumption_count_12m=None,
    )
    assert builder.deferred_recommendation(row, GATED).blocking_reason == "no OAR similarity run has evaluated this material yet"


# --- Blend -----------------------------------------------------------------------------------------------------------


class _NeverTouchedSession:
    """``evaluate_rows`` must return before it reads anything for a row the gate stops."""

    def __getattr__(self, name):  # pragma: no cover - only reached on failure
        raise AssertionError(f"the blend read from the database ({name}) for a gated row")


@pytest.mark.parametrize("history", ["COLD_START", "NO_HISTORY", None])
def test_gated_rows_are_never_blended(history):
    row = oar_row(history, consumption_count_12m=9, criticality="CRITICAL")  # ELIGIBLE, estimate succeeded
    assert builder.conversion_for(row, GATED).eligibility is ConversionEligibility.ELIGIBLE
    assert blend_path.evaluate_rows(_NeverTouchedSession(), [row], GATED) == {}


class _ReachedTheBlend(Exception):
    """Raised by the first read the blend makes, to show a row got past the gate without running the rest."""


def _stop_at_first_read(monkeypatch):
    def reached(session):
        raise _ReachedTheBlend

    monkeypatch.setattr(blend_path, "last_complete_month", reached)


def test_a_sufficient_eligible_row_still_reaches_the_blend_reads(monkeypatch):
    _stop_at_first_read(monkeypatch)
    row = oar_row("SUFFICIENT", consumption_count_12m=9, criticality="CRITICAL")
    with pytest.raises(_ReachedTheBlend):
        blend_path.evaluate_rows(object(), [row], GATED)


def test_switch_off_lets_a_cold_start_row_reach_the_blend_again(monkeypatch):
    _stop_at_first_read(monkeypatch)
    with pytest.raises(_ReachedTheBlend):
        blend_path.evaluate_rows(object(), [oar_row("COLD_START", consumption_count_12m=9)], UNGATED)


# --- Visibility in the application -----------------------------------------------------------------------------------

BASE = datetime(2026, 10, 1, tzinfo=timezone.utc)
_n = {"n": 0}


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (I7ApprovalChainStep, Recommendation, ApprovalLedgerEntry, DecliningDemandEvaluation, StagedMaterial, StagedMaterialPlant):
        copy = model.__table__.to_metadata(metadata)
        copy.indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def rec(material, history, eligibility, *, status="NOT_EVALUABLE", is_oar=True, rop=None):
    _n["n"] += 1
    return Recommendation(
        recommendation_id=f"REC-{material}", sap_material_number=material, sap_plant_code="1300",
        feature_run_id=1, forecast_run_id=1, inventory_run_id=1, oar_run_id=1, policy_id="p", policy_version=1,
        formula_version="f", status=status, impact_status="X", is_oar=is_oar, history_status=history,
        conversion_eligibility=eligibility, recommended_rop=rop, recommended_max_stock=None if rop is None else rop * 2,
        generated_at=BASE + timedelta(minutes=_n["n"]),
    )


def listed(db, **filters):
    args = dict(
        status=None, plant=None, material=None, demand_class=None, is_oar=None, confidence=None, criticality=None,
        generated_from=None, generated_to=None, demand_type=None, search=None, criticality_level=None,
        status_group=None, risk=None,
    )
    args.update(filters)
    response = api.list_recommendations(session=db, page=1, page_size=50, sort="generated_at", sort_desc=True, **args)
    return {item.material for item in response.items}, response


@pytest.mark.parametrize("eligibility", ["ELIGIBLE", "NOT_ELIGIBLE", "UNKNOWN", None])
def test_cold_start_is_hidden_whatever_its_conversion_verdict(db, eligibility):
    db.add(rec("COLD", "COLD_START", eligibility))
    db.commit()
    assert listed(db)[0] == set()


@pytest.mark.parametrize("eligibility", ["ELIGIBLE", "NOT_ELIGIBLE", "UNKNOWN", None])
def test_no_history_is_listed_whatever_its_conversion_verdict_and_without_values(db, eligibility):
    db.add(rec("NOHIST", "NO_HISTORY", eligibility))
    db.commit()
    shown, response = listed(db)
    assert shown == {"NOHIST"}
    item = response.items[0]
    assert item.status == "NOT_EVALUABLE"
    assert item.recommended.rop is None and item.recommended.max_stock is None
    assert item.history_status == "NO_HISTORY"
    assert item.conversion_eligibility == eligibility


def test_no_history_survives_a_has_recommended_free_list_but_has_recommended_still_means_values(db):
    db.add(rec("NOHIST", "NO_HISTORY", "ELIGIBLE"))
    db.add(rec("SUFF", "SUFFICIENT", "ELIGIBLE", status="READY_FOR_REVIEW", rop=Decimal(5)))
    db.commit()
    assert listed(db)[0] == {"NOHIST", "SUFF"}
    assert listed(db, has_recommended=True)[0] == {"SUFF"}  # NO_HISTORY does not count as a generated recommendation


def test_sufficient_history_stays_listed(db):
    db.add(rec("SUFF", "SUFFICIENT", "NOT_ELIGIBLE", status="READY_FOR_REVIEW", rop=Decimal(5)))
    db.commit()
    assert listed(db)[0] == {"SUFF"}


def test_missing_history_status_is_not_listed(db):
    db.add(rec("UNKNOWN", None, "ELIGIBLE"))
    db.commit()
    assert listed(db)[0] == set()


def test_a_cold_start_row_cannot_come_back_through_a_filter_or_the_material_search(db):
    db.add(rec("COLD", "COLD_START", "ELIGIBLE"))
    db.commit()
    assert listed(db, material="COLD")[0] == set()
    assert listed(db, search="COLD")[0] == set()
    assert listed(db, demand_type="oar")[0] == set()
    assert listed(db, status="NOT_EVALUABLE")[0] == set()


def test_pagination_total_follows_the_visibility_rule(db):
    db.add(rec("COLD", "COLD_START", "ELIGIBLE"))
    db.add(rec("NOHIST", "NO_HISTORY", "NOT_ELIGIBLE"))
    db.add(rec("SUFF", "SUFFICIENT", "ELIGIBLE", status="READY_FOR_REVIEW", rop=Decimal(5)))
    db.commit()
    shown, response = listed(db)
    assert shown == {"NOHIST", "SUFF"}
    assert response.total == 2


def test_a_not_oar_row_with_cold_start_history_is_hidden_too(db):
    db.add(rec("STOCK", "COLD_START", None, is_oar=False))
    db.add(rec("STOCK2", "SUFFICIENT", None, is_oar=False))
    db.commit()
    assert listed(db)[0] == {"STOCK2"}


@pytest.mark.parametrize(
    "status", ["PENDING_APPROVAL", "APPROVED", "SAP_EXECUTION_PENDING", "REJECTED", "ADOPTED", "SENT_BACK", "HELD"]
)
def test_a_cold_start_row_is_hidden_in_every_status_but_never_rewritten(db, status):
    db.add(rec("INFLIGHT", "COLD_START", "ELIGIBLE", status=status, rop=Decimal(5)))
    db.commit()
    assert listed(db)[0] == set()
    db.expire_all()
    row = db.query(Recommendation).one()
    assert row.status == status and row.recommended_rop == Decimal(5)


def test_the_visibility_rule_does_not_depend_on_the_recommendation_switch():
    # history_visible() takes no policy: switching the gate off must not put COLD_START back in the list.
    import inspect

    assert not inspect.signature(api.history_visible).parameters


# --- Approval and adoption protection --------------------------------------------------------------------------------


def test_an_oar_row_without_values_cannot_be_submitted_even_when_eligible(db):
    row = rec("NOHIST", "NO_HISTORY", "ELIGIBLE", status="READY_FOR_REVIEW")
    db.add(row)
    db.commit()
    with pytest.raises(WorkflowError):
        ledger.submit_for_approval(db, row, actor_id="u1", policy=GATED)
    assert row.status == "READY_FOR_REVIEW"
    assert db.query(ApprovalLedgerEntry).count() == 0


def test_a_not_evaluable_row_cannot_be_submitted(db):
    row = rec("COLD", "COLD_START", "ELIGIBLE", status="NOT_EVALUABLE")
    db.add(row)
    db.commit()
    with pytest.raises(WorkflowError):
        ledger.submit_for_approval(db, row, actor_id="u1", policy=GATED)
    assert db.query(ApprovalLedgerEntry).count() == 0


def test_an_oar_row_with_values_is_still_submittable(db):
    row = rec("SUFF", "SUFFICIENT", "ELIGIBLE", status="READY_FOR_REVIEW", rop=Decimal(5))
    row.chain_index = 0
    row.adjustment_count = 0
    db.add(row)
    db.commit()
    ledger.submit_for_approval(db, row, actor_id="u1", policy=GATED)
    assert row.status == "PENDING_APPROVAL"


def test_adoption_tracking_only_ever_sees_rows_handed_to_sap():
    handed_off = set(adoption_api.HANDED_OFF_STATUSES)
    assert "NOT_EVALUABLE" not in handed_off and "READY_FOR_REVIEW" not in handed_off


def test_an_eligible_oar_row_without_values_is_not_actionable(db):
    db.add(rec("NOHIST", "NO_HISTORY", "ELIGIBLE"))
    db.commit()
    assert listed(db, actionable=True)[0] == set()


def test_no_history_is_listed_even_though_its_demand_class_is_unclassified(db):
    """Phase 3 gives UNCLASSIFIED to every material without enough history. That must not hide a NO_HISTORY row."""
    for material, history in (("NOHIST", "NO_HISTORY"), ("COLD", "COLD_START"), ("SUFF", "SUFFICIENT")):
        row = rec(material, history, "ELIGIBLE", status="READY_FOR_REVIEW", rop=Decimal(5))
        row.demand_class = "UNCLASSIFIED"
        db.add(row)
    db.commit()
    assert listed(db)[0] == {"NOHIST", "SUFF"}


def test_a_cold_start_row_is_hidden_whatever_its_demand_class(db):
    for material, demand_class in (("C1", None), ("C2", "UNCLASSIFIED"), ("C3", "LUMPY")):
        row = rec(material, "COLD_START", "ELIGIBLE", status="READY_FOR_REVIEW", rop=Decimal(5))
        row.demand_class = demand_class
        db.add(row)
    db.commit()
    assert listed(db)[0] == set()


# --- MISSING_DATA: an unusable history window ---------------------------------------------------------------------


@pytest.mark.parametrize("criticality", ["NORMAL", "CRITICAL"])
def test_missing_data_history_gets_no_values_and_the_window_reason(criticality):
    built = builder.build_oar_recommendation(oar_row("MISSING_DATA", criticality=criticality), GATED)
    assert_no_values(built)
    assert built.blocking_reason == INCOMPLETE_HISTORY_WINDOW
    assert "missing or incomplete" in built.factors[0].detail


def test_missing_data_is_never_blended_and_a_deferred_row_says_the_same():
    row = oar_row("MISSING_DATA", consumption_count_12m=9, criticality="CRITICAL")
    assert blend_path.evaluate_rows(_NeverTouchedSession(), [row], GATED) == {}
    deferred = SimpleNamespace(
        sap_material_number="4000000030", sap_plant_code="1300", history_status="MISSING_DATA", criticality="CRITICAL",
        feature_run_id=1, unit_price=None,
    )
    assert builder.deferred_recommendation(deferred, GATED).blocking_reason == INCOMPLETE_HISTORY_WINDOW


@pytest.mark.parametrize("eligibility", ["ELIGIBLE", "NOT_ELIGIBLE", "UNKNOWN", None])
def test_missing_data_rows_stay_listed_as_not_evaluable_so_the_data_problem_is_visible(db, eligibility):
    db.add(rec("GAP", "MISSING_DATA", eligibility))
    db.commit()
    shown, response = listed(db)
    assert shown == {"GAP"}
    item = response.items[0]
    assert item.status == "NOT_EVALUABLE" and item.history_status == "MISSING_DATA"
    assert item.recommended.rop is None


def test_the_switch_off_still_lets_nothing_through_for_missing_data_only_when_explicit():
    # With the gate switched off the earlier behaviour is restored deliberately (that is what the switch is for).
    assert builder.history_gate_reason("MISSING_DATA", UNGATED) is None
    assert builder.history_gate_reason("MISSING_DATA", GATED) == INCOMPLETE_HISTORY_WINDOW
