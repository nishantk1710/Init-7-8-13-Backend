"""SAP adoption tracking: the window from the SAP handover, SAP's current MARC values checked every night.

SQLite with only the tables the check reads and writes. What SAP holds now (the nightly copy of MARC) is a fake the
test edits per material-plant, and the nightly MARC refresh completions are rows the test adds -- so these prove what
the tracker decides and records, not the SQL that reads MARC.

Timeline used throughout: handed over 20 Oct, window to 27 Oct (7 days). The nightly refresh runs at 23:00 UTC and the
check the next evening, so the first refresh after the window is the one of 28 Oct.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import MetaData, create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.i7 import adoption as adoption_api
from app.initiatives.i7.adapters.planning_values import PlanningValuesReader
from app.initiatives.i7.pipeline_scheduler import SchedulePolicy, adoption_check_step, tick
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.recommendations.types import AdoptionStatus
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation, SapAdoptionCheck, SapAdoptionResult
from app.models.i7_reverse import ReverseApprovalLedger, ReverseConversionRequest, ReverseRecommendation
from app.models.i7_staging import StagedMaterialPlant
from app.models.ingestion import ODataRefreshCompletion

HANDED_OFF = date(2026, 10, 20)
WINDOW_DAYS = PolicyDocument().adoption.monitoring_window_days
WINDOW_END = date(2026, 10, 27)


def utc(year, month, day, hour=9):
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


def day(n: int) -> date:
    """``n`` days after the handover."""
    return date(2026, 10, 20 + n)


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (
        Recommendation, SapAdoptionResult, ApprovalLedgerEntry, SapAdoptionCheck, ODataRefreshCompletion,
        StagedMaterialPlant, ReverseConversionRequest, ReverseApprovalLedger, ReverseRecommendation,
    ):
        model.__table__.to_metadata(metadata).indexes.clear()  # some indexes are declared twice; SQLite refuses that
    metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


class FakeSap:
    """SAP's current MARC values per (material, plant). A material-plant not set has no MARC row."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict] = {}
        self.calls: list[tuple[str, str]] = []

    def set(self, material="M1", plant="1300", *, rop=None, max_stock=None, mrp="VB") -> None:
        self.rows[(material, plant)] = {
            "mrp_type": mrp,
            "minbe": None if rop is None else str(rop),
            "mabst": None if max_stock is None else str(max_stock),
        }


@pytest.fixture
def sap(monkeypatch):
    fake = FakeSap()

    def current(self, material, plant):
        fake.calls.append((material, plant))
        values = fake.rows.get((material, plant))
        return dict(values) if values is not None else None

    monkeypatch.setattr(PlanningValuesReader, "current", current)
    return fake


def refreshed(factory, on: date, *, entity_set="MaterialPlantSet", scope="whole") -> None:
    """The nightly MARC refresh completed at 23:00 UTC on ``on``."""
    with factory() as session:
        session.add(ODataRefreshCompletion(
            entity_set=entity_set, scope=scope, rows=100, completed_at=datetime(on.year, on.month, on.day, 23, tzinfo=timezone.utc),
        ))
        session.commit()


def refreshed_every_night(factory, first: date, last: date) -> None:
    for n in range((last - first).days + 1):
        refreshed(factory, date.fromordinal(first.toordinal() + n))


def add_recommendation(
    session, material="M1", plant="1300", *, status="SAP_EXECUTION_PENDING", handed_off=HANDED_OFF,
    rop=10, max_stock=15, current_rop=5, current_max=8, is_oar=False, eligibility=None, staged_mrp="VB",
    safety_stock=None, current_safety_stock=None,
):
    """A recommendation SAP is asked to adopt. Baseline (SAP at generation): ROP 5, max 8 by default."""
    rid = f"REC-{material}-{plant}"
    session.add(
        Recommendation(
            recommendation_id=rid, sap_material_number=material, sap_plant_code=plant,
            feature_run_id=1, forecast_run_id=1, inventory_run_id=1, oar_run_id=1, policy_id="p",
            policy_version=1, formula_version="f", status=status, impact_status="X", is_oar=is_oar,
            conversion_eligibility=eligibility,
            recommended_rop=None if rop is None else D(rop), recommended_max_stock=None if max_stock is None else D(max_stock),
            current_rop=None if current_rop is None else D(current_rop),
            current_max_stock=None if current_max is None else D(current_max),
            recommended_safety_stock=safety_stock, current_safety_stock=current_safety_stock,
            generated_at=utc(2026, 10, 1),
        )
    )
    session.add(StagedMaterialPlant(sap_material_number=material, sap_plant_code=plant, mrp_type=staged_mrp, staging_run_id=1, source_table="n_marc"))
    session.add(ApprovalLedgerEntry(
        recommendation_id=rid, recommendation_version=1, actor_id="u", actor_role="Plant Head",
        action="APPROVE", previous_status="PENDING_APPROVAL", new_status="PENDING_APPROVAL",
        timestamp=utc(2026, 10, 9),  # an earlier role: not the handover
    ))
    if handed_off is not None:
        session.add(ApprovalLedgerEntry(
            recommendation_id=rid, recommendation_version=1, actor_id="u2", actor_role="Plant Head",
            action="APPROVE", previous_status="PENDING_APPROVAL", new_status="SAP_EXECUTION_PENDING",
            timestamp=datetime(handed_off.year, handed_off.month, handed_off.day, 9, tzinfo=timezone.utc),
        ))
    session.commit()
    return rid


def add_stock_to_oar_request(session, material="M9", plant="1300", *, baseline_mrp="VB", minbe=20, mabst=40):
    """A Stock item to OAR request handed to SAP on 20 Oct, raised from run 7 (baseline: SAP at that run)."""
    session.add(ReverseRecommendation(
        run_id=7, sort_order=1, sap_material_number=material, sap_plant_code=plant, mrp_type=baseline_mrp,
        category="Recommended for OAR", reason="SPARSE", detail="d", decision_rule=1, issues_latest_12m=1,
        months_with_use_12m=1, issues_prior_12m=0, lifetime_months_with_use=1, lead_time_bucket="<90",
        minbe=D(minbe), mabst=D(mabst),
    ))
    request = ReverseConversionRequest(
        sap_material_number=material, sap_plant_code=plant, status="SAP_EXECUTION_PENDING", run_id=7,
        reason="SPARSE", detail="d", submitted_by="u",
    )
    session.add(request)
    session.commit()
    session.add(ReverseApprovalLedger(
        request_id=request.id, actor_id="u2", actor_role="Plant Head", action="APPROVE",
        previous_status="PENDING_APPROVAL", new_status="SAP_EXECUTION_PENDING", timestamp=utc(2026, 10, 20),
    ))
    session.commit()
    return f"REV-{request.id}"


def run(factory, on: date):
    return adoption_api.run_daily_adoption_check(factory, on)


def summary(factory, key):
    with factory() as session:
        return session.execute(select(SapAdoptionResult).where(SapAdoptionResult.recommendation_id == key)).scalar_one()


def history(factory, key):
    with factory() as session:
        return session.execute(
            select(SapAdoptionCheck).where(SapAdoptionCheck.tracking_key == key).order_by(SapAdoptionCheck.check_date)
        ).scalars().all()


def view(factory, rid, today, handed_off=HANDED_OFF):
    with factory() as session:
        row = session.execute(select(Recommendation).where(Recommendation.recommendation_id == rid)).scalar_one()
        return adoption_api._build_view(session, row, PolicyDocument(), handed_off, today)


# --- the window ------------------------------------------------------------------------------------------------------


def test_the_window_is_seven_days_from_the_handover(factory, sap):
    rid = add_recommendation(factory())
    sap.set(rop=5, max_stock=8)

    v = view(factory, rid, today=day(3))

    assert WINDOW_DAYS == 7
    assert (v.approved_on, v.window_ends_on, v.window_open) == (HANDED_OFF, WINDOW_END, True)


def test_a_recommendation_still_awaiting_approval_is_not_tracked_and_never_reads_sap(factory, sap):
    with factory() as session:
        rid = add_recommendation(session, status="PENDING_APPROVAL", handed_off=None)
    sap.set(rop=10, max_stock=15)

    v = view(factory, rid, today=day(3), handed_off=None)
    result = run(factory, day(3))

    assert v.pending and "Waiting for final approval" in v.detail
    assert result.checked == 0 and sap.calls == []
    assert history(factory, rid) == []


# --- stock item ------------------------------------------------------------------------------------------------------


def test_exact_values_are_adopted_and_tracking_stops(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=10, max_stock=15)

    first = run(factory, day(1))
    later = run(factory, day(2))

    s = summary(factory, rid)
    assert (first.checked, first.adopted) == (1, 1)
    assert (s.status, s.adopted_on, s.finalised_on) == ("ADOPTED", day(1), day(1))
    assert (later.checked, later.skipped) == (0, 1)  # full adoption confirmed: not checked again
    assert len(history(factory, rid)) == 1


def test_a_later_hand_over_of_the_same_material_plant_is_tracked_afresh(factory, sap):
    """The recommendation id is stable per material-plant, so a later quarter's recommendation for it is handed over
    under the same key. The earlier hand-over's FINAL result must neither skip nor be overwritten by the new one."""
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=10, max_stock=15)
    run(factory, day(1))  # the October hand-over: adopted, final
    later = date(2027, 1, 10)
    with factory() as session:
        session.add(ApprovalLedgerEntry(
            recommendation_id=rid, recommendation_version=2, actor_id="u2", actor_role="Plant Head",
            action="APPROVE", previous_status="PENDING_APPROVAL", new_status="SAP_EXECUTION_PENDING",
            timestamp=datetime(later.year, later.month, later.day, 9, tzinfo=timezone.utc),
        ))
        session.commit()
    sap.set(rop=5, max_stock=8)  # nothing changed in SAP yet for the new hand-over

    result = run(factory, later + timedelta(days=1))

    assert (result.checked, result.adopted) == (1, 0)
    with factory() as session:
        rows = session.execute(
            select(SapAdoptionResult).where(SapAdoptionResult.recommendation_id == rid).order_by(SapAdoptionResult.id)
        ).scalars().all()
    assert [(r.window_start, r.status, r.finalised_on) for r in rows] == [
        (HANDED_OFF, "ADOPTED", day(1)),  # the October result is kept as it was
        (later, "UNKNOWN", None),  # the January hand-over has its own, still-open result
    ]


def test_partial_on_day_one_and_full_on_day_two(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=9, max_stock=8)  # ROP moved up towards 10; max untouched

    run(factory, day(1))
    s = summary(factory, rid)
    assert (s.status, s.first_partial_on, s.finalised_on) == ("PARTIALLY_ADOPTED", day(1), None)

    sap.set(rop=10, max_stock=15)
    run(factory, day(2))

    s = summary(factory, rid)
    assert (s.status, s.first_partial_on, s.adopted_on, s.finalised_on) == ("ADOPTED", day(1), day(2), day(2))
    assert [h.observed_status for h in history(factory, rid)] == ["PARTIALLY_ADOPTED", "ADOPTED"]


def test_partial_continuing_to_day_seven_is_final_partial_once_a_later_refresh_is_on_record(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=10, max_stock=99)  # ROP exact, max far: partial
    refreshed_every_night(factory, day(0), day(6))

    for n in range(1, 8):
        run(factory, day(n))
    assert summary(factory, rid).status == "PARTIALLY_ADOPTED" and summary(factory, rid).finalised_on is None

    refreshed(factory, day(7))  # the window's last day: still inside it
    run(factory, day(8))
    assert summary(factory, rid).finalised_on is None and summary(factory, rid).outcome_note == "AWAITING_REFRESH"

    refreshed(factory, day(8))  # the first refresh after the window
    run(factory, day(9))
    s = summary(factory, rid)
    assert (s.status, s.finalised_on, s.outcome_note) == ("PARTIALLY_ADOPTED", day(9), None)


def test_no_adoption_by_day_seven_stays_pending_until_a_post_window_refresh_then_not_adopted(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=5, max_stock=8)  # nothing changed

    run(factory, day(3))
    assert summary(factory, rid).status == "UNKNOWN"  # window open: pending

    run(factory, day(9))  # window over, but no refresh after it is on record
    s = summary(factory, rid)
    assert (s.status, s.outcome_note, s.finalised_on) == ("UNKNOWN", "AWAITING_REFRESH", None)
    assert view(factory, rid, today=day(9)).pending

    refreshed(factory, day(9))
    run(factory, day(10))
    s = summary(factory, rid)
    assert (s.status, s.finalised_on) == ("NOT_ADOPTED", day(10))
    assert "closed on 27 Oct 2026 without the approved values" in s.detail


def test_full_adoption_followed_by_a_reversal_keeps_adopted_and_the_history_shows_it(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=10, max_stock=15)
    run(factory, day(2))

    sap.set(rop=5, max_stock=8)  # reverted on day 5
    with factory() as session:  # even if someone views the page, a reversal does not downgrade it
        assert view(factory, rid, today=day(5)).result.status is AdoptionStatus.ADOPTED

    assert summary(factory, rid).status == "ADOPTED"


def test_a_partial_followed_by_a_reversal_keeps_partial_and_records_the_reversal(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=9, max_stock=8)
    run(factory, day(1))
    sap.set(rop=5, max_stock=8)  # reverted
    run(factory, day(2))

    s = summary(factory, rid)
    assert (s.status, s.last_observed_status) == ("PARTIALLY_ADOPTED", "NOT_ADOPTED")
    assert [h.observed_status for h in history(factory, rid)] == ["PARTIALLY_ADOPTED", "NOT_ADOPTED"]
    assert "Partial adoption was seen on 21 Oct 2026" in s.detail


def test_values_moved_the_wrong_way_are_not_counted(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=3, max_stock=6)  # increases were recommended (5 -> 10, 8 -> 15); SAP lowered both

    run(factory, day(1))

    assert summary(factory, rid).last_observed_status == "NOT_ADOPTED"
    assert summary(factory, rid).status == "UNKNOWN"  # window open: still pending


def test_a_stock_item_needing_no_sap_change_is_never_tracked(factory, sap):
    """Approved values equal to SAP's own (an approver adjusted to them): nothing to adopt, so the actionable rule
    keeps it out of tracking altogether -- it is never reported Not adopted."""
    with factory() as session:
        rid = add_recommendation(session, current_rop=10, current_max=15)
    sap.set(rop=10, max_stock=15)

    result = run(factory, day(1))

    assert result.checked == 0 and history(factory, rid) == []


def test_already_satisfied_is_adopted_with_a_note_and_needs_no_sap_change(factory, sap):
    """A Stock item to OAR request for a material already on OAR ordering when it was raised."""
    with factory() as session:
        key = add_stock_to_oar_request(session, baseline_mrp="ND")
    sap.set("M9", rop=20, max_stock=40, mrp="ND")

    run(factory, day(1))
    later = run(factory, day(2))

    s = summary(factory, key)
    assert (s.status, s.outcome_note, s.adopted_on, s.finalised_on) == ("ADOPTED", "ALREADY_SATISFIED", None, day(1))
    assert "No SAP change was needed" in s.detail
    assert later.checked == 0  # final at once


def test_the_page_says_already_satisfied_without_changing_the_status_values(factory, sap):
    """The status stays one of the four existing values; already_satisfied and outcome_note say why."""
    from app.initiatives.i7.adoption_tracking import evaluate as ev
    from app.initiatives.i7.adoption_tracking import tracker

    with factory() as session:
        row = session.get(Recommendation, add_recommendation(session) and 1)
        subject = tracker.recommendation_subject(row, HANDED_OFF, "VB")
        subject = tracker.Subject(**{**subject.__dict__, "baseline": ev.SapValues(D(10), D(15), "VB")})
        assessment = tracker.assess(session, subject, day(1), 7, reader=PlanningValuesReader(session), refresh_at=None)
        v = adoption_api._view_from(assessment, False)

    assert v.result.status is AdoptionStatus.ADOPTED and v.already_satisfied and v.outcome_note == "ALREADY_SATISFIED"


def test_the_baseline_is_captured_once_and_never_overwritten(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=7, max_stock=8)
    run(factory, day(1))
    with factory() as session:  # the recommendation row's "current" figures change later (e.g. a re-stage)
        row = session.execute(select(Recommendation)).scalar_one()
        row.current_rop = D(7)
        session.commit()
    run(factory, day(2))

    s = summary(factory, rid)
    assert (s.baseline_rop, s.baseline_max_stock, s.baseline_mrp_type) == (D(5), D(8), "VB")
    assert (s.approved_rop, s.approved_max_stock) == (D(10), D(15))


def test_a_missing_marc_row_is_unknown_and_never_not_adopted(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    refreshed(factory, day(9))

    run(factory, day(3))
    run(factory, day(10))

    s = summary(factory, rid)
    assert (s.status, s.outcome_note, s.finalised_on) == ("UNKNOWN", "NO_MARC_ROW", None)
    assert [h.marc_row_found for h in history(factory, rid)] == [False, False]


def test_history_records_the_refresh_read_and_every_value(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    refreshed(factory, day(0))
    sap.set(rop=9, max_stock=8)

    run(factory, day(1))

    [h] = history(factory, rid)
    assert (h.check_date, h.marc_refresh_at.replace(tzinfo=timezone.utc)) == (day(1), datetime(2026, 10, 20, 23, tzinfo=timezone.utc))
    assert (h.current_rop, h.current_max_stock, h.current_mrp_type) == (D(9), D(8), "VB")
    assert (h.baseline_rop, h.approved_rop, h.observed_status) == (D(5), D(10), "PARTIALLY_ADOPTED")
    assert (h.sap_material_number, h.sap_plant_code, h.subject_type) == ("M1", "1300", "STOCK_ITEM")


def test_a_reading_from_a_refresh_after_the_window_does_not_count(factory, sap):
    """SAP changed on day 8: the refresh that carries it is after the window, so it is not an adoption in the window."""
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=5, max_stock=8)
    run(factory, day(3))
    refreshed(factory, day(8))
    sap.set(rop=10, max_stock=15)

    run(factory, day(9))

    s = summary(factory, rid)
    assert (s.status, s.last_observed_status) == ("NOT_ADOPTED", "ADOPTED")


# --- OAR to stock item -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mrp", ["VB", "VM"])
def test_oar_to_stock_with_a_min_max_type_and_exact_values_is_adopted(factory, sap, mrp):
    with factory() as session:
        rid = add_recommendation(session, is_oar=True, eligibility="ELIGIBLE", current_rop=0, current_max=0, staged_mrp="PD")
    sap.set(rop=10, max_stock=15, mrp=mrp)

    run(factory, day(1))

    s = summary(factory, rid)
    assert (s.status, s.subject_type, s.baseline_mrp_type, s.target_mrp_types) == ("ADOPTED", "OAR_TO_STOCK", "PD", "VB,VM")


def test_oar_to_stock_with_vb_and_values_moved_up_is_partial(factory, sap):
    with factory() as session:
        rid = add_recommendation(session, is_oar=True, eligibility="ELIGIBLE", current_rop=0, current_max=0, staged_mrp="PD")
    sap.set(rop=4, max_stock=6, mrp="VB")  # up from 0, not yet the approved 10 / 15

    run(factory, day(1))

    assert summary(factory, rid).status == "PARTIALLY_ADOPTED"


def test_oar_to_stock_without_the_mrp_type_change_is_never_adopted(factory, sap):
    with factory() as session:
        rid = add_recommendation(session, is_oar=True, eligibility="ELIGIBLE", current_rop=0, current_max=0, staged_mrp="PD")
    sap.set(rop=10, max_stock=15, mrp="PD")  # values exact, but still OAR
    refreshed(factory, day(8))

    run(factory, day(1))
    run(factory, day(9))

    s = summary(factory, rid)
    assert (s.status, s.finalised_on) == ("NOT_ADOPTED", day(9))


# --- stock item to OAR -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mrp", ["ND", "PD"])
def test_stock_to_oar_is_adopted_on_nd_or_pd_with_nonzero_rop_and_max(factory, sap, mrp):
    with factory() as session:
        key = add_stock_to_oar_request(session)
    sap.set("M9", rop=20, max_stock=40, mrp=mrp)  # SAP kept the old values: still adopted

    summary_run = run(factory, day(1))

    s = summary(factory, key)
    assert (summary_run.adopted, s.status, s.subject_type, s.request_id) == (1, "ADOPTED", "STOCK_TO_OAR", int(key[4:]))
    assert (s.baseline_mrp_type, s.baseline_rop, s.target_mrp_types) == ("VB", D(20), "ND,PD")


def test_stock_to_oar_still_on_min_max_after_the_window_is_not_adopted(factory, sap):
    with factory() as session:
        key = add_stock_to_oar_request(session)
    sap.set("M9", rop=0, max_stock=0, mrp="VB")  # zeros alone are not the conversion
    refreshed(factory, day(8))

    run(factory, day(9))

    assert summary(factory, key).status == "NOT_ADOPTED"


def test_stock_to_oar_results_count_in_the_monthly_adoptions(factory, sap):
    """Tracked in the same table, under REV-<id>: Stock item to OAR results are counted in adoptions per month."""
    from app.initiatives.i7.reporting.monthly_activity import _adoptions_by_month

    with factory() as session:
        key = add_stock_to_oar_request(session)
    sap.set("M9", rop=20, max_stock=40, mrp="ND")
    run(factory, day(1))

    with factory() as session:
        assert summary(factory, key).status == "ADOPTED"
        assert _adoptions_by_month(session, date(2026, 10, 1), date(2026, 11, 1)) == {(2026, 10): 1}


# --- plants, repeats, failures ---------------------------------------------------------------------------------------


def test_the_same_material_in_plants_1300_and_1500_is_tracked_separately(factory, sap):
    with factory() as session:
        black_mountain = add_recommendation(session, "M1", "1300")
        gamsberg = add_recommendation(session, "M1", "1500")
    sap.set("M1", "1300", rop=10, max_stock=15)
    sap.set("M1", "1500", rop=5, max_stock=8)

    run(factory, day(1))

    assert summary(factory, black_mountain).status == "ADOPTED"
    assert summary(factory, gamsberg).status == "UNKNOWN"
    assert summary(factory, gamsberg).last_observed_status == "NOT_ADOPTED"


def test_running_twice_on_the_same_day_writes_nothing_more(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=9, max_stock=8)

    first = run(factory, day(1))
    reads = len(sap.calls)
    second = run(factory, day(1))

    assert (first.checked, second.checked, second.skipped) == (1, 0, 1)
    assert len(sap.calls) == reads
    assert len(history(factory, rid)) == 1
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(SapAdoptionResult)) == 1


def test_viewing_the_page_writes_nothing(factory, sap):
    with factory() as session:
        rid = add_recommendation(session)
    sap.set(rop=10, max_stock=15)

    view(factory, rid, today=day(1))

    with factory() as session:
        assert session.scalar(select(func.count()).select_from(SapAdoptionResult)) == 0
        assert session.scalar(select(func.count()).select_from(SapAdoptionCheck)) == 0


def test_a_handed_over_recommendation_with_no_approval_on_the_ledger_is_skipped(factory, sap):
    with factory() as session:
        rid = add_recommendation(session, handed_off=None)

    result = run(factory, day(3))

    assert (result.checked, result.skipped) == (0, 1)
    assert history(factory, rid) == []


def test_one_failing_item_does_not_stop_the_rest(factory, sap, monkeypatch):
    from app.initiatives.i7.adoption_tracking import tracker

    with factory() as session:
        add_recommendation(session, "M1")
        add_recommendation(session, "M2")
    sap.set("M1", rop=10, max_stock=15)
    sap.set("M2", rop=10, max_stock=15)
    real = tracker.assess

    def flaky(session, subject, *a, **kw):
        if subject.material == "M1":
            raise RuntimeError("boom")
        return real(session, subject, *a, **kw)

    monkeypatch.setattr(tracker, "assess", flaky)

    result = run(factory, day(1))

    assert (result.checked, result.failed) == (1, 1)


# --- safety stock is not tracked ---------------------------------------------------------------------------------------


def test_a_safety_stock_only_recommendation_never_enters_tracking(factory, sap):
    with factory() as session:
        rid = add_recommendation(session, rop=5, max_stock=8, safety_stock=D(4), current_safety_stock=D(1))

    result = run(factory, day(1))

    assert result.checked == 0 and history(factory, rid) == []


def test_a_recommendation_with_safety_stock_and_a_rop_change_is_tracked_on_rop_and_max_only(factory, sap):
    with factory() as session:
        rid = add_recommendation(session, safety_stock=D(4), current_safety_stock=D(1))
    sap.set(rop=10, max_stock=15)

    run(factory, day(1))

    s = summary(factory, rid)
    assert s.status == "ADOPTED"
    assert "safety" not in (s.expected_fields or "").lower()


# --- the nightly timer -----------------------------------------------------------------------------------------


def policy(**kw):
    return SchedulePolicy(hour_utc=20, retries=0, interval_seconds=300, initial_delay_seconds=0, **kw)


def at(hour, minute, day=1):
    return datetime(2026, 10, 20 + day, hour, minute, tzinfo=timezone.utc)


def pipeline_quiet(monkeypatch):
    from app.initiatives.i7 import pipeline_scheduler

    monkeypatch.setattr(pipeline_scheduler, "_tick_pipeline", lambda *a, **k: "no run: unchanged")


def test_the_nightly_tick_runs_the_adoption_step_when_it_is_on(monkeypatch):
    pipeline_quiet(monkeypatch)
    seen = []

    out = tick(
        policy(adoption_check_enabled=True), session_factory=lambda: None, runner=lambda r: "",
        now=at(20, 5), adoption=lambda factory, now: seen.append(now) or "2 checked",
    )

    assert seen == [at(20, 5)]
    assert "adoption: 2 checked" in out


def test_the_nightly_tick_skips_the_adoption_step_when_it_is_off(monkeypatch):
    pipeline_quiet(monkeypatch)
    seen = []

    tick(
        policy(adoption_check_enabled=False), session_factory=lambda: None, runner=lambda r: "",
        now=at(20, 5), adoption=lambda factory, now: seen.append(now) or "x",
    )

    assert seen == []


def test_a_failing_adoption_step_is_reported_and_never_raised(monkeypatch):
    pipeline_quiet(monkeypatch)

    def boom(factory, now):
        raise RuntimeError("db down")

    out = tick(
        policy(adoption_check_enabled=True), session_factory=lambda: None, runner=lambda r: "",
        now=at(20, 5), adoption=boom,
    )

    assert "adoption failed: RuntimeError" in out


def test_the_step_does_nothing_more_once_it_has_finished_cleanly_for_the_day(factory, sap):
    with factory() as session:
        add_recommendation(session)
    step = adoption_check_step()

    first = step(factory, datetime(2026, 10, 22, 20, 5, tzinfo=timezone.utc))
    again = step(factory, datetime(2026, 10, 22, 20, 10, tzinfo=timezone.utc))
    next_day = step(factory, datetime(2026, 10, 23, 20, 5, tzinfo=timezone.utc))

    assert first.startswith("1 checked")
    assert again == "already checked today"
    assert next_day.startswith("1 checked")
