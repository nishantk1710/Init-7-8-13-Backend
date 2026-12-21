"""Phase 6: a criticality-review decision outlives the run that raised it; switching methods shows the right row.

Generation, the ledger and the list run for real against in-memory SQLite (only the upstream loaders are replaced), so what is
asserted is what a person would see.
"""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import MetaData, create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i7 import recommendations as api
from app.core.criticality import CriticalityTier
from app.initiatives.i7.kpi_formulas import working_capital
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy
from app.initiatives.i7.recommendations import ledger, rationale, service
from app.initiatives.i7.recommendations.types import LifecycleStatus
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_features import DecliningDemandEvaluation
from app.models.i7_recommendation import ApprovalLedgerEntry, CriticalityReviewDecision, Recommendation, not_superseded
from app.models.i7_staging import StagedMaterial, StagedMaterialPlant
from tests.i7.test_oar_history_gate import oar_row
from tests.i7.test_oar_sizing_pipeline import feature_row

D = Decimal
LEVELS = {"CRITICAL": 0.98, "IMPACT": 0.90, "INSURANCE": 0.90, "NORMAL": 0.95, "DORMANT": 0.85, "CAPITAL": 0.95}


def policy(method="oar_statistic", **sizing) -> PolicyDocument:
    matrix = tuple((ServiceLevelKey(criticality=CriticalityTier(t), circuit=None), v) for t, v in LEVELS.items())
    sizing.setdefault("shadow", False)
    return PolicyDocument(service_level=ServiceLevelPolicy(matrix=matrix), oar_sizing=OarSizingPolicy(method=method, **sizing))


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (I7ApprovalChainStep, Recommendation, ApprovalLedgerEntry, DecliningDemandEvaluation, StagedMaterial,
                  StagedMaterialPlant, CriticalityReviewDecision):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    return engine


@pytest.fixture
def gen(engine, monkeypatch):
    """``gen(policy, rows, oar_rows=None)``: one real recommendation generation over ``rows``."""
    monkeypatch.setattr(service, "get_sessionmaker", lambda: (lambda: Session(engine)))
    monkeypatch.setattr(service.repository, "latest_inventory_run", lambda s: None)
    monkeypatch.setattr(service.repository, "load_effective_series", lambda s, r: {})
    monkeypatch.setattr(service.repository, "load_uncovered_oar_targets", lambda s, run: [])
    monkeypatch.setattr(
        service, "_generate_rationales",
        lambda built, workers: [rationale.RationaleResult(text="why", source="DETERMINISTIC_FALLBACK") for _ in built],
    )

    def run(pol, rows, oar_rows=None):
        monkeypatch.setattr(service.repository, "latest_oar_run", lambda s: 7 if oar_rows is not None else None)
        monkeypatch.setattr(service.repository, "load_own_usage_inputs", lambda s, run_id: rows)
        monkeypatch.setattr(service.repository, "load_oar_inputs", lambda s, run_id: oar_rows or [])
        result = service.generate_recommendations(pol)
        assert result.error is None, result.error
        return result

    return run


def review_feature(**overrides):
    """A CRITICAL material with no usable history: a criticality review."""
    base = dict(criticality="CRITICAL", history_status="NO_HISTORY", oar_history_tier="NONE", oar_demand_months=0,
                oar_issue_events=0, oar_total_qty=D(0), oar_mean_monthly_qty=D(0), oar_demand_pattern="UNCLASSIFIED",
                consumption_count_12m=0, feature_run_id=11)
    base.update(overrides)
    return feature_row(**base)


def newest(engine, material="4000000001") -> Recommendation:
    """The row the app shows for the material-plant: the highest id that is not SUPERSEDED."""
    with Session(engine) as session:
        row = session.scalars(
            select(Recommendation)
            .where(Recommendation.sap_material_number == material, not_superseded())
            .order_by(Recommendation.id.desc())
        ).first()
        session.expunge_all()
        return row


def decide(engine, choice, comment="decided", material="4000000001", by="alice"):
    with Session(engine) as session:
        row = session.scalars(select(Recommendation).where(Recommendation.sap_material_number == material).order_by(Recommendation.id.desc())).first()
        ledger.choose_criticality_review(session, row, by, choice, comment)
        session.commit()


def decisions(engine):
    with Session(engine) as session:
        return [(d.choice, d.superseded_at is not None, d.superseded_reason, d.criticality, d.history_tier)
                for d in session.scalars(select(CriticalityReviewDecision).order_by(CriticalityReviewDecision.id))]


def listed(engine, **filters):
    with Session(engine) as session:
        args = dict(status=None, plant=None, material=None, demand_class=None, is_oar=None, confidence=None, criticality=None,
                    generated_from=None, generated_to=None, demand_type=None, search=None, criticality_level=None, status_group=None, risk=None)
        args.update(filters)
        response = api.list_recommendations(session=session, page=1, page_size=50, sort="generated_at", sort_desc=True, **args)
        return {item.material: item for item in response.items}


# --- "Normal" is a downgrade recommendation, not a rejection ----------------------------------------------------------


def test_normal_ends_in_a_downgrade_recommendation_that_is_not_counted_as_a_rejection(engine, gen):
    gen(policy(), [review_feature()])
    row = newest(engine)
    assert (row.status, row.sizing_action) == ("NOT_EVALUABLE", "CRITICALITY_REVIEW")
    decide(engine, "NORMAL", "Spare liner, no process stops without it.")
    row = newest(engine)
    assert row.status == LifecycleStatus.DOWNGRADE_RECOMMENDED.value != LifecycleStatus.REJECTED.value

    shown = listed(engine)["4000000001"]
    assert shown.status == "DOWNGRADE_RECOMMENDED"  # the app's STATUS_MAP shows this raw status as "Closed"
    assert listed(engine, status_group="Closed").keys() == {"4000000001"}
    assert listed(engine, status_group="Rejected") == {} and listed(engine, status_group="Pending Review") == {}

    with Session(engine) as session:
        rejected = session.scalar(select(func.count()).select_from(Recommendation).where(Recommendation.status.in_(("REJECTED", "SENT_BACK"))))
        assert rejected == 0


def test_the_downgrade_is_left_out_of_the_working_capital_figures(engine, gen):
    gen(policy(), [review_feature(unit_price=D(1000), current_reorder_point=D(5))])
    decide(engine, "NORMAL", "not a stopper")
    with Session(engine) as session:
        row = session.scalars(select(Recommendation)).one()
        row.recommended_rop = D(1)  # even with numbers on it (it has none), a downgrade must not count
        counted = session.scalars(select(Recommendation.id).where(working_capital.oar_rule())).all()
        assert row.id not in counted
        assert "criticality downgrade" in working_capital.why_not_counted(
            unit_price=D(1000), currency="ZAR", current_rop=D(5), recommended_rop=D(1), conversion_eligibility="ELIGIBLE",
            status=row.status, manually_converted=False,
        )
    assert LifecycleStatus.DOWNGRADE_RECOMMENDED.value not in working_capital.REQUEST_COUNTED_STATUSES
    assert "REJECTED" not in working_capital.REQUEST_COUNTED_STATUSES


# --- the decision outlives the run --------------------------------------------------------------------------------------


def test_a_rerun_after_the_decision_does_not_raise_the_review_again(engine, gen):
    gen(policy(), [review_feature()])
    decide(engine, "NORMAL", "not a stopper")
    result = gen(policy(), [review_feature(feature_run_id=12)])  # a new pipeline run: new inputs, so a new row
    assert result.recommendations_written == 1 and result.decisions_superseded == 0
    row = newest(engine)
    assert row.feature_run_id == 12
    assert row.status == "DOWNGRADE_RECOMMENDED" and row.sizing_action is None
    assert (row.criticality_review_choice, row.criticality_review_by) == ("NORMAL", "alice")
    assert row.criticality_review_at is not None and row.recommended_rop is None
    assert "Criticality downgrade recommended" in row.factors_text and "not a stopper" in row.factors_text
    assert decisions(engine) == [("NORMAL", False, None, "CRITICAL", "NONE")]  # still in force, nothing duplicated


def test_the_pending_change_keeps_showing_run_after_run_until_the_criticality_changes(engine, gen):
    gen(policy(), [review_feature()])
    decide(engine, "NORMAL", "not a stopper")
    for run in (12, 13, 14):
        gen(policy(), [review_feature(feature_run_id=run)])
        assert listed(engine)["4000000001"].status == "DOWNGRADE_RECOMMENDED"


def test_a_criticality_change_in_zmm065_ends_the_decision(engine, gen):
    gen(policy(), [review_feature()])
    decide(engine, "NORMAL", "not a stopper")
    result = gen(policy(), [review_feature(feature_run_id=12, criticality="NORMAL")])  # the inventory team made the change in SAP
    assert result.decisions_superseded == 1
    assert decisions(engine) == [("NORMAL", True, "CRITICALITY_CHANGED", "CRITICAL", "NONE")]
    row = newest(engine)
    assert row.status == "NOT_EVALUABLE" and row.sizing_action is None and row.criticality_review_choice is None
    assert "criticality_review_superseded=CRITICALITY_CHANGED" in row.calculation_trace


def test_a_change_of_history_tier_raises_the_review_again(engine, gen):
    gen(policy(), [review_feature()])
    decide(engine, "NORMAL", "not a stopper")
    result = gen(policy(), [review_feature(feature_run_id=12, oar_history_tier="TOO_NEW", history_status="COLD_START", oar_window_months=3)])
    assert result.decisions_superseded == 1
    assert decisions(engine) == [("NORMAL", True, "HISTORY_TIER_CHANGED", "CRITICAL", "NONE")]
    row = newest(engine)
    assert (row.status, row.sizing_action, row.criticality_review_choice) == ("NOT_EVALUABLE", "CRITICALITY_REVIEW", None)
    assert ledger.criticality_review_pending(row)  # asked again


def test_a_different_critical_tier_is_also_a_change_of_criticality(engine, gen):
    gen(policy(), [review_feature()])
    decide(engine, "NORMAL", "not a stopper")
    gen(policy(), [review_feature(feature_run_id=12, criticality="IMPACT")])
    assert decisions(engine)[0][1:3] == (True, "CRITICALITY_CHANGED")
    assert newest(engine).sizing_action == "CRITICALITY_REVIEW"


def test_a_new_decision_replaces_the_old_one(engine, gen):
    gen(policy(), [review_feature()])
    decide(engine, "NORMAL", "first view")
    gen(policy(), [review_feature(feature_run_id=12, oar_history_tier="TOO_NEW", history_status="COLD_START", oar_window_months=3)])
    decide(engine, "INSURANCE_MINIMUM", "second view")
    assert [(c, sup) for c, sup, *_ in decisions(engine)] == [("NORMAL", True), ("INSURANCE_MINIMUM", False)]


# --- the insurance minimum is visibly not sized -------------------------------------------------------------------------


def test_insurance_values_say_they_were_not_sized_in_the_ledger_on_the_row_and_on_every_later_run(engine, gen):
    gen(policy(), [review_feature()])
    decide(engine, "INSURANCE_MINIMUM", "Pump stops the mill.")
    row = newest(engine)
    assert (row.status, row.recommended_rop, row.recommended_max_stock, row.values_source) == ("READY_FOR_REVIEW", D(0), D(1), "INSURANCE_MINIMUM")
    with Session(engine) as session:
        entry = session.scalars(select(ApprovalLedgerEntry)).one()
    assert "insurance-minimum choice, not sized" in entry.comment and "Pump stops the mill." in entry.comment
    assert (entry.actor_id, entry.action) == ("alice", "CRIT_REVIEW")

    gen(policy(), [review_feature(feature_run_id=12)])
    again = newest(engine)
    assert again.feature_run_id == 12 and again.status == "READY_FOR_REVIEW"
    assert (again.recommended_rop, again.recommended_max_stock, again.values_source) == (D(0), D(1), "INSURANCE_MINIMUM")
    assert again.sizing_action == "CRITICALITY_REVIEW" and not ledger.criticality_review_pending(again)  # chosen: not asked again
    assert "Insurance minimum (not sized)" in again.factors_text and again.criticality_review_by == "alice"


def test_a_sized_row_says_sized(engine, gen):
    gen(policy(), [feature_row()])
    assert newest(engine).values_source == "SIZED"
    gen(policy(), [review_feature(sap_material_number="NOVALUES")])
    assert newest(engine, "NOVALUES").values_source is None


def test_the_comment_is_required(engine, gen):
    gen(policy(), [review_feature()])
    with Session(engine) as session:
        row = session.scalars(select(Recommendation)).one()
        for blank in (None, "", "   "):
            with pytest.raises(Exception, match="needs a comment"):
                ledger.choose_criticality_review(session, row, "alice", "NORMAL", blank)
        assert row.status == "NOT_EVALUABLE" and session.scalars(select(CriticalityReviewDecision)).all() == []


# --- visibility of eligible rows ----------------------------------------------------------------------------------------


def test_an_eligible_material_that_cannot_be_sized_is_listed_as_not_evaluable_with_its_reason(engine, gen):
    eligible = feature_row(sap_material_number="ELIGIBLE", criticality="NORMAL", history_status="COLD_START", oar_history_tier="TOO_NEW",
                           oar_window_months=3, consumption_count_12m=9)
    hidden = feature_row(sap_material_number="NOT_ELIGIBLE", criticality="NORMAL", history_status="COLD_START", oar_history_tier="TOO_NEW",
                         oar_window_months=3, consumption_count_12m=1)
    gen(policy(), [eligible, hidden])
    shown = listed(engine)
    assert set(shown) == {"ELIGIBLE"}
    item = shown["ELIGIBLE"]
    assert (item.status, item.conversion_eligibility) == ("NOT_EVALUABLE", "ELIGIBLE")
    assert item.blocking_reason == "INSUFFICIENT_HISTORY"


# --- switching the method -----------------------------------------------------------------------------------------------


def similarity_rows():
    return [oar_row("SUFFICIENT", sap_material_number="4000000001", feature_run_id=11, oar_run_id=7)]


def own_rows():
    return [feature_row(feature_run_id=11)]


def row_method(engine):
    row = newest(engine)
    return row.sizing_method_used, row.id


def all_rows(engine, material="4000000001"):
    with Session(engine) as session:
        return [(r.id, r.sizing_method_used, r.status, r.status_before_supersede, r.superseded_by_id)
                for r in session.scalars(select(Recommendation).where(Recommendation.sap_material_number == material).order_by(Recommendation.id))]


def test_switching_statistic_to_similarity_and_back_shows_the_selected_methods_row_and_deletes_nothing(engine, gen):
    """Same upstream runs throughout, so unchanged inputs: the older method's row is reused, not rewritten. The app must still show
    the row of the method now selected, the reused row must not look new, and no row is ever deleted."""
    first = gen(policy("oar_statistic"), own_rows())
    assert (first.recommendations_written, row_method(engine)[0]) == (1, "oar_statistic")
    stat_id = row_method(engine)[1]
    stat_generated = newest(engine).generated_at

    second = gen(policy("similarity"), [], oar_rows=similarity_rows())
    assert (second.recommendations_written, row_method(engine)[0]) == (1, "similarity")
    assert listed(engine)["4000000001"].status == "READY_FOR_REVIEW"
    sim_id = row_method(engine)[1]
    assert sim_id > stat_id

    third = gen(policy("oar_statistic"), own_rows())
    assert third.recommendations_written == 0 and third.reused_existing == 1  # nothing new was written ...
    assert third.reactivated == 1 and third.not_resurfaced == 0
    assert row_method(engine) == ("oar_statistic", stat_id)  # ... the app shows the statistic row again
    assert newest(engine).generated_at == stat_generated  # an old row, not presented as new
    assert all_rows(engine) == [(stat_id, "oar_statistic", "READY_FOR_REVIEW", None, None),
                                (sim_id, "similarity", "SUPERSEDED", "READY_FOR_REVIEW", stat_id)]  # stepped aside, kept, pointing at its replacement
    assert listed(engine)["4000000001"].status == "READY_FOR_REVIEW" and len(listed(engine)) == 1

    fourth = gen(policy("similarity"), [], oar_rows=similarity_rows())  # back again: the superseded row is made current, not rewritten
    assert fourth.recommendations_written == 0 and fourth.reactivated == 1
    assert row_method(engine) == ("similarity", sim_id)
    assert all_rows(engine) == [(stat_id, "oar_statistic", "READY_FOR_REVIEW", None, None), (sim_id, "similarity", "READY_FOR_REVIEW", None, None)]

    fifth = gen(policy("oar_statistic"), own_rows())
    assert fifth.reactivated == 1 and row_method(engine) == ("oar_statistic", stat_id)
    assert [r[0] for r in all_rows(engine)] == [stat_id, sim_id]  # the same two rows through five runs


def test_no_row_is_ever_deleted(engine, gen):
    """Whatever the switching and whatever the state of the row on top, every id ever written is still there."""
    seen: set[int] = set()
    for step, (method, own, oar) in enumerate([
        ("oar_statistic", own_rows(), None), ("similarity", [], similarity_rows()), ("oar_statistic", own_rows(), None),
        ("similarity", [], similarity_rows()), ("oar_model", own_rows(), None), ("oar_statistic", own_rows(), None),
    ]):
        gen(policy(method), own, oar_rows=oar)
        with Session(engine) as session:
            ids = set(session.scalars(select(Recommendation.id)))
        assert seen <= ids, f"a row disappeared at step {step}"
        seen = ids
    # a row someone acted on, and a protected one, are never touched either
    with Session(engine) as session:
        for row in session.scalars(select(Recommendation)):
            row.status = "REJECTED" if row.sizing_method_used == "oar_model" else row.status
        session.commit()
    gen(policy("oar_statistic"), own_rows())
    with Session(engine) as session:
        assert seen <= set(session.scalars(select(Recommendation.id)))


def test_a_row_someone_acted_on_is_never_superseded_to_resurface_an_older_one(engine, gen):
    gen(policy("oar_statistic"), own_rows())
    stat_id = row_method(engine)[1]
    gen(policy("similarity"), [], oar_rows=similarity_rows())
    with Session(engine) as session:  # the similarity row was rejected: a person acted on it, and REJECTED is not protected
        row = session.scalars(select(Recommendation).order_by(Recommendation.id.desc())).first()
        row.status = "REJECTED"
        session.commit()
        similarity_id = row.id
    third = gen(policy("oar_statistic"), own_rows())
    assert third.reactivated == 0 and third.not_resurfaced == 1
    assert row_method(engine) == ("similarity", similarity_id) and similarity_id > stat_id
    assert newest(engine).status == "REJECTED"
    assert [r[2] for r in all_rows(engine)] == ["READY_FOR_REVIEW", "REJECTED"]  # nothing superseded


def test_a_superseded_row_cannot_hide_a_protected_one(engine, gen):
    """The dangerous case: A is current, B (higher id) is superseded; A goes into approval. The next run must still see that A is in the
    chain and leave the material-plant alone -- a protection check that read B as the newest row would let a run build over it."""
    gen(policy("oar_statistic"), own_rows())
    gen(policy("similarity"), [], oar_rows=similarity_rows())
    gen(policy("oar_statistic"), own_rows())  # B superseded, A current
    with Session(engine) as session:
        a = session.scalars(select(Recommendation).where(Recommendation.sizing_method_used == "oar_statistic")).one()
        a.status = "PENDING_APPROVAL"
        session.commit()
        a_id = a.id
    for method, rows, oar in (("oar_statistic", own_rows(), None), ("similarity", [], similarity_rows()), ("oar_model", own_rows(), None)):
        result = gen(policy(method), rows, oar_rows=oar)
        assert result.recommendations_written == 0 and result.held_in_approval == 1, method
    assert row_method(engine) == ("oar_statistic", a_id) and newest(engine).status == "PENDING_APPROVAL"
    assert [r[2] for r in all_rows(engine)] == ["PENDING_APPROVAL", "SUPERSEDED"]


def test_a_new_feature_run_writes_new_rows_whichever_method_was_before(engine, gen):
    gen(policy("oar_statistic"), own_rows())
    gen(policy("similarity"), [], oar_rows=similarity_rows())
    result = gen(policy("oar_statistic"), [feature_row(feature_run_id=12)])
    assert result.recommendations_written == 1 and result.reactivated == 0
    assert row_method(engine)[0] == "oar_statistic" and newest(engine).feature_run_id == 12
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Recommendation)) == 3  # one per run, none overwritten or removed


@pytest.mark.parametrize("status", ["PENDING_APPROVAL", "APPROVED", "SAP_EXECUTION_PENDING", "HELD", "ADJUSTED", "SENT_BACK"])
def test_a_protected_row_is_untouched_whichever_method_runs(engine, gen, status):
    gen(policy("oar_statistic"), own_rows())
    with Session(engine) as session:
        row = session.scalars(select(Recommendation)).one()
        row.status = status
        session.commit()
        before = (row.id, row.status, row.sizing_method_used, row.recommended_rop, row.generated_at)
    for method, kwargs in (("similarity", dict(rows=[], oar_rows=similarity_rows())), ("oar_statistic", dict(rows=own_rows())),
                           ("oar_model", dict(rows=own_rows()))):
        result = gen(policy(method), kwargs["rows"], oar_rows=kwargs.get("oar_rows"))
        assert result.recommendations_written == 0 and result.held_in_approval == 1
        after = newest(engine)
        assert (after.id, after.status, after.sizing_method_used, after.recommended_rop, after.generated_at) == before
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Recommendation)) == 1
