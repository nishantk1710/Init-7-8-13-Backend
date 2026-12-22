"""Phase 6: switching methods shows the right row (nothing is deleted); eligible rows that cannot be sized are listed and filterable.

Generation, the ledger and the list run for real against in-memory SQLite (only the upstream loaders are replaced), so what is
asserted is what a person would see.
"""

from decimal import Decimal

import pytest
from sqlalchemy import MetaData, create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i7 import recommendations as api
from app.core.criticality import CriticalityTier
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy
from app.initiatives.i7.recommendations import rationale, service
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_features import DecliningDemandEvaluation
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation, not_superseded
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
                  StagedMaterialPlant):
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


def listed(engine, **filters):
    with Session(engine) as session:
        args = dict(status=None, plant=None, material=None, demand_class=None, is_oar=None, confidence=None, criticality=None,
                    generated_from=None, generated_to=None, demand_type=None, search=None, criticality_level=None, status_group=None, risk=None)
        args.update(filters)
        response = api.list_recommendations(session=session, page=1, page_size=50, sort="generated_at", sort_desc=True, **args)
        return {item.material: item for item in response.items}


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


# --- a critical part with no usable history is treated like any other ---------------------------------------------------------


def critical_no_history(material="CRIT_NONE", **overrides):
    base = dict(sap_material_number=material, criticality="CRITICAL", history_status="NO_HISTORY", oar_history_tier="NONE",
                oar_demand_months=0, oar_issue_events=0, oar_total_qty=D(0), oar_mean_monthly_qty=D(0),
                oar_demand_pattern="UNCLASSIFIED", consumption_count_12m=0)
    base.update(overrides)
    return feature_row(**base)


def test_a_critical_part_with_no_or_too_little_history_gets_no_value_and_no_review_under_the_own_usage_methods(engine, gen):
    """Same answer as any other part: NOT_EVALUABLE, INSUFFICIENT_HISTORY, re-evaluated automatically. No reviewer, no insurance minimum."""
    none = critical_no_history()
    too_new = critical_no_history("CRIT_NEW", history_status="COLD_START", oar_history_tier="TOO_NEW", oar_window_months=3, consumption_count_12m=2)
    for method in ("oar_statistic", "oar_model"):
        gen(policy(method, shadow=False), [none, too_new])
        for material in ("CRIT_NONE", "CRIT_NEW"):
            row = newest(engine, material)
            assert (row.status, row.blocking_reason) == ("NOT_EVALUABLE", "INSUFFICIENT_HISTORY"), (method, material)
            assert row.recommended_rop is None and row.recommended_max_stock is None
            assert row.sizing_method_used == method


def test_the_eligible_no_history_filter_finds_exactly_the_eligible_parts_with_no_consumption_history(engine, gen):
    """CRIT_NONE: eligible (critical) and no consumption history at all.  CRIT_NEW: eligible but it has some history (too new).
    NORMAL_RICH: eligible and sized.  The filter is ELIGIBLE and history status NO_HISTORY: nothing else."""
    rows = [
        critical_no_history(),
        critical_no_history("CRIT_NEW", history_status="COLD_START", oar_history_tier="TOO_NEW", oar_window_months=3, consumption_count_12m=2),
        feature_row(sap_material_number="NORMAL_RICH", criticality="NORMAL", consumption_count_12m=9),
    ]
    gen(policy(), rows)
    assert set(listed(engine)) == {"CRIT_NONE", "CRIT_NEW", "NORMAL_RICH"}
    assert set(listed(engine, conversion_eligibility="ELIGIBLE")) == {"CRIT_NONE", "CRIT_NEW", "NORMAL_RICH"}
    assert set(listed(engine, conversion_eligibility="ELIGIBLE_NO_HISTORY")) == {"CRIT_NONE"}
    assert set(listed(engine, conversion_eligibility="NOT_ELIGIBLE")) == set()


def test_under_similarity_an_eligible_part_with_no_history_is_sized_from_similar_materials_and_the_filter_finds_it(engine, gen):
    """The similarity path is unchanged: the business wants critical parts with no usage sized from similar materials."""
    row = oar_row("NO_HISTORY", sap_material_number="4000000001", feature_run_id=11, oar_run_id=7)
    gen(policy("similarity"), [], oar_rows=[row])
    shown = listed(engine, conversion_eligibility="ELIGIBLE_NO_HISTORY")
    item = shown.get("4000000001")
    assert item is not None and item.conversion_eligibility == "ELIGIBLE" and item.status != "NOT_EVALUABLE"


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
