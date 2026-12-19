"""The manual I07 pipeline run ("Generate new recommendations").

Four layers, each tested where it lives:

* the retries (``manual_run.execute``) driving the REAL orchestrator with fake stages and an in-process lock;
* the recommendations stage's protection, with real tables (approval chain and SAP adoption window), so "not
  overwritten", "no duplicate" and "still the newest row the pages read" are checked on rows, not on mocks;
* the quarterly timer's independence from manual runs;
* the API: Inventory Controller only, a required reason, the nightly window, one a day, one at a time.

No database server: SQLite in memory, as the other I07 pipeline tests.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.i7 import pipeline_runs as api
from app.api.i7.deps import get_session
from app.core.security import Roles
from app.initiatives.i7 import manual_run
from app.initiatives.i7 import pipeline as pipeline_module
from app.initiatives.i7 import pipeline_scheduler as scheduler
from app.initiatives.i7.pipeline import STAGES, PipelineBusy, run_pipeline
from app.initiatives.i7.pipeline_scheduler import SchedulePolicy
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.recommendations import service
from app.initiatives.i7.recommendations.rationale import RationaleResult
from app.main import create_app
from app.models.i7_pipeline import STATUS_FAILED, STATUS_QUEUED, STATUS_SUCCEEDED, PipelineRun
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation, SapAdoptionResult
from tests.auth_helpers import TEST_USER_OID, auth_headers

PREFIX = "/api/v1/i7"
#: A Wednesday afternoon, mid-quarter, outside the nightly window.
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
CONFIG = manual_run.ManualRunConfig(max_attempts=4, retry_delay_seconds=600)


# --- Doubles -----------------------------------------------------------------------------------------------------------


class FakeLock:
    """``app.ingest.scheduler._Lock``'s shape; class-level so two instances contend like two workers."""

    held = False

    def __init__(self) -> None:
        self.acquired = False

    def acquire(self) -> bool:
        if FakeLock.held:
            return False
        FakeLock.held = self.acquired = True
        return True

    def release(self) -> None:
        if self.acquired:
            FakeLock.held = False
            self.acquired = False


class Stages:
    """Fake stages. ``fail_attempts`` attempts fail at ``fail_stage``; later attempts succeed."""

    def __init__(self, fail_attempts: int = 0, fail_stage: str = "forecasting") -> None:
        self.fail_attempts = fail_attempts
        self.fail_stage = fail_stage
        self.attempt = 0
        self.recommendation_kwargs: list[dict] = []

    def as_dict(self) -> dict:
        def make(name):
            def call(**kwargs):
                if name == "staging":
                    self.attempt += 1
                if name == "recommendations":
                    self.recommendation_kwargs.append(kwargs)
                if name == self.fail_stage and self.attempt <= self.fail_attempts:
                    return SimpleNamespace(status="failed", error=f"{name} broke on attempt {self.attempt}", run_id=None)
                return SimpleNamespace(status="succeeded", error=None, run_id=STAGES.index(name) + 100,
                                       deactivated=0, recommendations_written=5 if name == "recommendations" else 0)
            return call
        return {name: make(name) for name in STAGES}


@pytest.fixture(autouse=True)
def _reset_lock():
    FakeLock.held = False
    yield
    FakeLock.held = False


@pytest.fixture
def factory(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    # A copy without indexes: some index names repeat across tables, which SQLite (one namespace) refuses.
    metadata = MetaData()
    for model in (PipelineRun, Recommendation, ApprovalLedgerEntry, SapAdoptionResult):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    made = sessionmaker(bind=engine)
    monkeypatch.setattr(pipeline_module, "get_sessionmaker", lambda: made)
    monkeypatch.setattr(service, "get_sessionmaker", lambda: made)
    return made


def runner_for(stages: Stages, monkeypatch):
    """The production runner's shape: the real orchestrator on the queued row, as a manual run."""
    monkeypatch.setattr(pipeline_module, "_stage_callables", stages.as_dict)

    def run(run_id: int):
        return run_pipeline(trigger_reason=manual_run.MANUAL_TRIGGER_REASON, run_id=run_id, lock=FakeLock(),
                            protect_adoption_window=True)
    return run


def request(factory, *, now: datetime = NOW, actor: str = "ic-1", reason: str = "New lead times from vendor") -> int:
    with factory() as session:
        return manual_run.create_request(session, actor_id=actor, reason=reason, now=now)


def attempts(factory) -> list[PipelineRun]:
    with factory() as session:
        return session.execute(select(PipelineRun).order_by(PipelineRun.id)).scalars().all()


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


def execute(factory, run_id, runner, clock=None):
    clock = clock or Clock(NOW)
    return manual_run.execute(run_id, session_factory=factory, runner=runner, config=CONFIG,
                              sleep=clock.sleep, clock=clock)


# --- Success, failure and retries --------------------------------------------------------------------------------------


class TestManualRunAndRetries:
    def test_a_manual_run_succeeds_on_the_requested_row(self, factory, monkeypatch) -> None:
        stages = Stages()
        run_id = request(factory)

        assert execute(factory, run_id, runner_for(stages, monkeypatch)) == manual_run.STATE_SUCCEEDED

        [row] = attempts(factory)
        assert (row.id, row.status, row.trigger_reason) == (run_id, STATUS_SUCCEEDED, "manual")
        assert (row.requested_by, row.request_reason, row.attempt) == ("ic-1", "New lead times from vendor", 1)
        assert row.recommendations_written == 5
        # The recommendations stage was told to keep the SAP adoption window too -- only a manual run does that.
        assert stages.recommendation_kwargs == [{"protect_adoption_window": True}]

    def test_the_quarterly_run_still_calls_the_recommendations_stage_unchanged(self, factory, monkeypatch) -> None:
        stages = Stages()
        monkeypatch.setattr(pipeline_module, "_stage_callables", stages.as_dict)

        run_pipeline(trigger_reason="quarterly", lock=FakeLock())

        assert stages.recommendation_kwargs == [{}]

    def test_a_failure_is_retried_and_the_retry_succeeds(self, factory, monkeypatch) -> None:
        stages = Stages(fail_attempts=2)
        clock = Clock(NOW)
        run_id = request(factory)

        assert execute(factory, run_id, runner_for(stages, monkeypatch), clock) == manual_run.STATE_SUCCEEDED

        rows = attempts(factory)
        assert [(r.attempt, r.status) for r in rows] == [(1, STATUS_FAILED), (2, STATUS_FAILED), (3, STATUS_SUCCEEDED)]
        assert [r.retry_of_run_id for r in rows] == [None, run_id, run_id]
        assert all(r.trigger_reason == "manual" and r.requested_by == "ic-1" for r in rows)
        assert [r.failed_stage for r in rows] == ["forecasting", "forecasting", None]
        assert "attempt 1" in rows[0].error and "attempt 2" in rows[1].error
        assert all(r.next_retry_at is None for r in rows)  # cleared once each retry started
        assert clock.slept == [600, 600]

    def test_three_retries_at_most_and_all_four_failing_ends_failed(self, factory, monkeypatch) -> None:
        stages = Stages(fail_attempts=99)
        clock = Clock(NOW)
        run_id = request(factory)

        assert execute(factory, run_id, runner_for(stages, monkeypatch), clock) == manual_run.STATE_FAILED

        rows = attempts(factory)
        assert [r.attempt for r in rows] == [1, 2, 3, 4]
        assert all(r.status == STATUS_FAILED and r.error for r in rows)
        assert len(clock.slept) == 3
        with factory() as session:
            chain = manual_run.chain_for(session, session.get(PipelineRun, run_id), CONFIG)
        assert (chain.state, len(chain.attempts), chain.max_attempts) == ("failed", 4, 4)

    def test_a_raising_runner_is_recorded_and_retried(self, factory) -> None:
        calls = []

        def runner(run_id):
            calls.append(run_id)
            if len(calls) == 1:
                raise RuntimeError("database went away")
            with factory() as session:
                row = session.get(PipelineRun, run_id)
                row.status = STATUS_SUCCEEDED
                session.commit()
            return SimpleNamespace(ok=True)

        run_id = request(factory)
        assert execute(factory, run_id, runner) == manual_run.STATE_SUCCEEDED

        first, second = attempts(factory)
        assert first.status == STATUS_FAILED and "database went away" in first.error
        assert second.status == STATUS_SUCCEEDED and second.attempt == 2

    def test_a_held_lock_means_the_request_did_not_start_and_is_not_retried(self, factory) -> None:
        def busy(run_id):
            raise PipelineBusy("held")

        run_id = request(factory)
        assert execute(factory, run_id, busy) == manual_run.STATE_FAILED

        [row] = attempts(factory)
        assert row.status == STATUS_FAILED and row.error.startswith(manual_run.DID_NOT_START)
        with factory() as session:
            # It never ran, so it does not use up the day's manual run.
            assert manual_run.requests_on(session, NOW.date()) == 0

    def test_a_retry_may_run_in_the_nightly_window(self, factory, monkeypatch) -> None:
        clock = Clock(datetime(2026, 12, 16, 19, 55, tzinfo=timezone.utc))
        run_id = request(factory, now=clock.now)

        assert execute(factory, run_id, runner_for(Stages(fail_attempts=1), monkeypatch), clock) == "succeeded"

        first, retry = attempts(factory)
        assert "No retry" not in (first.error or "")
        assert retry.status == STATUS_SUCCEEDED and clock.slept == [600]

    def test_no_retry_after_a_quarterly_run_has_rebuilt_the_recommendations(self, factory, monkeypatch) -> None:
        stages = Stages(fail_attempts=99)
        inner = runner_for(stages, monkeypatch)
        run_id = request(factory)
        clock = Clock(NOW)

        def sleep_while_the_quarterly_run_succeeds(seconds):
            clock.sleep(seconds)
            with factory() as session:
                # The real clock, not the fake one: the pipeline stamps the manual run with the real time,
                # and "rebuilt since" compares the two. A fixed date here stops being "after" it once the
                # real date passes it.
                session.add(
                    PipelineRun(status=STATUS_SUCCEEDED, trigger_reason="quarterly", started_at=datetime.now(timezone.utc))
                )
                session.commit()

        result = manual_run.execute(run_id, session_factory=factory, runner=inner, config=CONFIG,
                                    sleep=sleep_while_the_quarterly_run_succeeds, clock=clock)

        assert result == "failed"
        manual_rows = [r for r in attempts(factory) if r.trigger_reason == "manual"]
        assert len(manual_rows) == 1 and "has since rebuilt" in manual_rows[0].error

    def test_a_stale_queued_request_is_closed_by_the_next_run(self, factory, monkeypatch) -> None:
        orphan = request(factory, now=NOW - timedelta(hours=2))
        monkeypatch.setattr(pipeline_module, "_stage_callables", Stages().as_dict)

        run_pipeline(trigger_reason="quarterly", lock=FakeLock())

        with factory() as session:
            assert session.get(PipelineRun, orphan).status == "abandoned"


# --- Protection: the recommendations stage, with real tables -----------------------------------------------------------

TODAY = date.today()


def seed(session, material, status, *, inventory_run_id=1, rop=(5, 10), handed_over_days_ago=None, rid=None):
    rid = rid or f"REC-STD-{material}-1300"
    session.add(Recommendation(
        recommendation_id=rid, sap_material_number=material, sap_plant_code="1300", feature_run_id=1,
        forecast_run_id=1, inventory_run_id=inventory_run_id, oar_run_id=None, policy_id="p", policy_version=1,
        formula_version="f", status=status, impact_status="CHANGED", is_oar=False,
        current_rop=D(rop[0]), recommended_rop=D(rop[1]), current_max_stock=D(8), recommended_max_stock=D(15),
    ))
    if handed_over_days_ago is not None:
        session.add(ApprovalLedgerEntry(
            recommendation_id=rid, recommendation_version=1, actor_id="a", actor_role="PLANT_HEAD", action="APPROVE",
            previous_status="PENDING_APPROVAL", new_status="SAP_EXECUTION_PENDING",
            timestamp=datetime.combine(TODAY - timedelta(days=handed_over_days_ago), datetime.min.time(),
                                       tzinfo=timezone.utc),
        ))
    session.commit()


def generate(monkeypatch, materials, *, inventory_run_id=2, manual=True):
    """Run the real stage on a new inventory run, building one recommendation per material (ROP 12)."""
    rows = [SimpleNamespace(sap_material_number=m, sap_plant_code="1300") for m in materials]
    monkeypatch.setattr(service.repository, "latest_inventory_run", lambda s: inventory_run_id)
    monkeypatch.setattr(service.repository, "latest_oar_run", lambda s: None)
    monkeypatch.setattr(service.repository, "forecast_run_for_inventory_run", lambda s, run: 1)
    monkeypatch.setattr(service.repository, "load_normal_inputs", lambda s, inv, fc: rows)
    monkeypatch.setattr(service.builder, "build_normal_recommendation", lambda row, policy: row)
    monkeypatch.setattr(service, "_generate_rationales",
                        lambda built, workers: [RationaleResult(text="why", source="TEMPLATE") for _ in built])

    def to_row(item, outcome, policy=None):
        return dict(
            recommendation_id=f"REC-STD-{item.sap_material_number}-1300", sap_material_number=item.sap_material_number,
            sap_plant_code="1300", feature_run_id=1, forecast_run_id=1, inventory_run_id=inventory_run_id,
            oar_run_id=None, policy_id="p", policy_version=1, formula_version="f", status="READY_FOR_REVIEW",
            impact_status="CHANGED", is_oar=False, current_rop=D(5), recommended_rop=D(12), current_max_stock=D(8),
            recommended_max_stock=D(20),
        )

    monkeypatch.setattr(service, "_to_row", to_row)
    return service.generate_recommendations(PolicyDocument(), protect_adoption_window=manual)


def newest(session) -> dict[str, Recommendation]:
    from app.api.i7.recommendations import _latest_only

    rows = session.execute(_latest_only(select(Recommendation))).scalars().all()
    return {row.sap_material_number: row for row in rows}


class TestProtectedRecommendations:
    STATUSES = {
        "PENDING": "PENDING_APPROVAL", "RETURNED": "SENT_BACK", "HELD": "HELD", "ADJUSTED": "ADJUSTED",
        "APPROVED": "APPROVED", "WAITING_SAP": "SAP_EXECUTION_PENDING",
        "REVIEW": "READY_FOR_REVIEW", "REJECTED": "REJECTED",
    }

    def test_pending_returned_and_held_keep_their_row_and_the_rest_are_regenerated(self, factory, monkeypatch):
        with factory() as session:
            for material, status in self.STATUSES.items():
                seed(session, material, status)
            before = {r.sap_material_number: (r.id, r.recommendation_id, r.recommended_rop, r.status)
                      for r in session.execute(select(Recommendation)).scalars()}

        result = generate(monkeypatch, list(self.STATUSES))

        assert result.error is None
        assert result.held_in_approval == 6 and result.recommendations_written == 2
        with factory() as session:
            latest = newest(session)
            for material in ("PENDING", "RETURNED", "HELD", "ADJUSTED", "APPROVED", "WAITING_SAP"):
                row = latest[material]
                # Same row: id, recommendation id, values and status untouched, and no second row.
                assert (row.id, row.recommendation_id, row.recommended_rop, row.status) == before[material]
                assert session.execute(select(func.count()).select_from(Recommendation).where(
                    Recommendation.sap_material_number == material)).scalar_one() == 1
            for material in ("REVIEW", "REJECTED"):
                assert latest[material].inventory_run_id == 2
                assert latest[material].recommended_rop == D(12)
                assert latest[material].status == "READY_FOR_REVIEW"

    def test_a_recommendation_inside_its_sap_adoption_window_is_kept_by_a_manual_run(self, factory, monkeypatch):
        with factory() as session:
            seed(session, "EXECUTED", "SAP_EXECUTED", handed_over_days_ago=3)
            seed(session, "FREE", "READY_FOR_REVIEW")

        result = generate(monkeypatch, ["EXECUTED", "FREE"])

        assert result.held_in_adoption == 1 and result.held_in_approval == 0
        with factory() as session:
            latest = newest(session)
            assert latest["EXECUTED"].status == "SAP_EXECUTED" and latest["EXECUTED"].inventory_run_id == 1
            assert latest["FREE"].inventory_run_id == 2
            # The adoption check still finds the handed-over row (it follows the newest row per material-plant).
            from app.api.i7.adoption import _handed_off_recommendations

            assert [r.sap_material_number for r in _handed_off_recommendations(session)] == ["EXECUTED"]

    def test_the_quarterly_run_keeps_its_existing_rule_for_the_adoption_window(self, factory, monkeypatch):
        with factory() as session:
            seed(session, "EXECUTED", "SAP_EXECUTED", handed_over_days_ago=3)

        result = generate(monkeypatch, ["EXECUTED"], manual=False)

        assert result.held_in_adoption == 0 and result.recommendations_written == 1

    def test_awaiting_the_sap_refresh_after_the_window_is_still_protected(self, factory, monkeypatch):
        with factory() as session:
            seed(session, "AWAITING", "SAP_EXECUTED", handed_over_days_ago=20)
            handed = TODAY - timedelta(days=20)
            session.add(SapAdoptionResult(recommendation_id="REC-STD-AWAITING-1300", status="UNKNOWN",
                                          window_start=handed, window_end=handed + timedelta(days=7),
                                          finalised_on=None, outcome_note="AWAITING_REFRESH"))
            session.commit()

        assert generate(monkeypatch, ["AWAITING"]).held_in_adoption == 1

    def test_a_finished_adoption_is_released_to_the_manual_run(self, factory, monkeypatch):
        with factory() as session:
            seed(session, "DONE", "SAP_EXECUTED", handed_over_days_ago=20)
            handed = TODAY - timedelta(days=20)
            session.add(SapAdoptionResult(recommendation_id="REC-STD-DONE-1300", status="NOT_ADOPTED",
                                          window_start=handed, finalised_on=handed + timedelta(days=9)))
            session.commit()

        result = generate(monkeypatch, ["DONE"])

        assert result.held_in_adoption == 0 and result.recommendations_written == 1

    def test_an_earlier_hand_over_finalised_does_not_release_a_newer_one(self, factory, monkeypatch):
        with factory() as session:
            seed(session, "AGAIN", "SAP_EXECUTED", handed_over_days_ago=20)
            older = TODAY - timedelta(days=120)
            session.add(SapAdoptionResult(recommendation_id="REC-STD-AGAIN-1300", status="ADOPTED",
                                          window_start=older, finalised_on=older + timedelta(days=2)))
            session.commit()

        assert generate(monkeypatch, ["AGAIN"]).held_in_adoption == 1

    def test_a_repeat_run_on_the_same_inputs_writes_no_duplicate(self, factory, monkeypatch):
        with factory() as session:
            seed(session, "A", "READY_FOR_REVIEW")

        first = generate(monkeypatch, ["A", "B"])
        second = generate(monkeypatch, ["A", "B"])

        assert (first.recommendations_written, second.recommendations_written, second.reused_existing) == (2, 0, 2)
        with factory() as session:
            assert session.execute(select(func.count()).select_from(Recommendation).where(
                Recommendation.inventory_run_id == 2)).scalar_one() == 2

    def test_a_failure_inside_the_stage_writes_nothing(self, factory, monkeypatch):
        with factory() as session:
            seed(session, "A", "READY_FOR_REVIEW")

        def broken(built, workers):
            raise RuntimeError("AI provider down")

        monkeypatch.setattr(service, "_generate_rationales", broken)
        rows = [SimpleNamespace(sap_material_number="A", sap_plant_code="1300")]
        monkeypatch.setattr(service.repository, "latest_inventory_run", lambda s: 2)
        monkeypatch.setattr(service.repository, "latest_oar_run", lambda s: None)
        monkeypatch.setattr(service.repository, "forecast_run_for_inventory_run", lambda s, run: 1)
        monkeypatch.setattr(service.repository, "load_normal_inputs", lambda s, inv, fc: rows)
        monkeypatch.setattr(service.builder, "build_normal_recommendation", lambda row, policy: row)

        result = service.generate_recommendations(PolicyDocument(), protect_adoption_window=True)

        assert result.status == "failed"
        with factory() as session:
            assert session.execute(select(func.count()).select_from(Recommendation)).scalar_one() == 1

    def test_the_pages_show_protected_and_new_recommendations_together(self, factory, monkeypatch):
        with factory() as session:
            seed(session, "PENDING", "PENDING_APPROVAL")
            seed(session, "EXECUTED", "SAP_EXECUTED", handed_over_days_ago=2)
            seed(session, "OLD", "READY_FOR_REVIEW")

        generate(monkeypatch, ["PENDING", "EXECUTED", "OLD", "NEW"])

        with factory() as session:
            latest = newest(session)
        assert {m: (r.status, r.inventory_run_id) for m, r in latest.items()} == {
            "PENDING": ("PENDING_APPROVAL", 1),
            "EXECUTED": ("SAP_EXECUTED", 1),
            "OLD": ("READY_FOR_REVIEW", 2),
            "NEW": ("READY_FOR_REVIEW", 2),
        }


# --- The quarterly timer -----------------------------------------------------------------------------------------------

POLICY = SchedulePolicy(hour_utc=20, retries=2, interval_seconds=300, initial_delay_seconds=0)
DUE = datetime(2027, 3, 1, tzinfo=timezone.utc)


def add_run(factory, status, reason, started_at, **extra):
    with factory() as session:
        session.add(PipelineRun(status=status, trigger_reason=reason, started_at=started_at, **extra))
        session.commit()


def tick(factory, monkeypatch, now):
    monkeypatch.setattr("app.initiatives.i7.watch.source_fingerprint", lambda session: "sha256:x")
    started = []
    outcome = scheduler._tick_pipeline(
        POLICY, session_factory=factory, runner=lambda reason: started.append(reason) or "ran", now=now
    )
    return outcome, started


class TestQuarterlyIndependence:
    def test_failed_manual_runs_do_not_use_up_the_quarterly_retries(self, factory, monkeypatch):
        for hour in (10, 11, 12, 13):
            add_run(factory, STATUS_FAILED, "manual", DUE + timedelta(days=1, hours=hour), requested_by="ic-1")

        outcome, started = tick(factory, monkeypatch, DUE + timedelta(days=1, hours=20, minutes=5))

        assert started == ["quarterly"], outcome

    def test_failed_quarterly_runs_still_use_them_up(self, factory, monkeypatch):
        for hour in (20, 22, 24):
            add_run(factory, STATUS_FAILED, "quarterly", DUE + timedelta(hours=hour))

        outcome, started = tick(factory, monkeypatch, DUE + timedelta(days=1, hours=20, minutes=5))

        assert started == [] and "retries exhausted" in outcome

    def test_a_successful_manual_run_in_the_catch_up_window_satisfies_the_quarter(self, factory, monkeypatch):
        add_run(factory, STATUS_SUCCEEDED, "manual", DUE + timedelta(days=2, hours=10), requested_by="ic-1")

        outcome, started = tick(factory, monkeypatch, DUE + timedelta(days=2, hours=20, minutes=5))

        assert started == [] and "has succeeded" in outcome

    def test_a_manual_run_before_the_due_date_does_not_skip_the_quarterly_run(self, factory, monkeypatch):
        add_run(factory, STATUS_SUCCEEDED, "manual", DUE - timedelta(days=3), requested_by="ic-1")

        outcome, started = tick(factory, monkeypatch, DUE + timedelta(hours=20, minutes=5))

        assert started == ["quarterly"], outcome

    def test_the_next_due_date_does_not_move_after_a_manual_run(self):
        assert scheduler.next_due_date(date(2026, 12, 16), POLICY) == date(2027, 3, 1)


# --- The API -----------------------------------------------------------------------------------------------------------


@pytest.fixture
def launched():
    return []


@pytest.fixture
def clock():
    return Clock(NOW)


@pytest.fixture
def client(factory, launched, clock):
    app = create_app()

    def _session():
        with factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[api.get_pipeline_lock_factory] = lambda: FakeLock
    app.dependency_overrides[api.get_manual_run_launcher] = lambda: (lambda run_id, config: launched.append(run_id))
    app.dependency_overrides[api.get_clock] = lambda: clock
    app.dependency_overrides[api.get_manual_run_config] = lambda: CONFIG
    yield TestClient(app)
    app.dependency_overrides.clear()


IC = {"roles": [Roles.INVENTORY_CONTROLLER]}


def start(client, reason="Vendor lead times changed", **headers):
    return client.post(f"{PREFIX}/pipeline-runs", json={"reason": reason}, headers=auth_headers(**(headers or IC)))


class TestApi:
    def test_an_inventory_controller_starts_a_run_and_gets_its_id_at_once(self, auth_enabled, client, factory,
                                                                         launched):
        response = start(client)

        assert response.status_code == 202, response.text
        body = response.json()
        assert body["state"] == "queued" and body["max_attempts"] == 4
        assert launched == [body["run_id"]]
        with factory() as session:
            row = session.get(PipelineRun, body["run_id"])
        assert (row.status, row.trigger_reason, row.requested_by, row.request_reason) == (
            STATUS_QUEUED, "manual", TEST_USER_OID, "Vendor lead times changed")

    @pytest.mark.parametrize("roles", [[Roles.VIEWER], [Roles.INVENTORY_CONTROLLER_APPROVER], [Roles.PLANT_HEAD], []])
    def test_anyone_else_is_refused(self, auth_enabled, client, launched, roles):
        response = start(client, roles=roles)

        assert response.status_code == 403
        assert launched == []

    def test_a_reason_is_required(self, auth_enabled, client, launched):
        assert start(client, reason="").status_code == 422
        assert start(client, reason="   ").status_code == 422
        assert launched == []

    def test_one_manual_run_a_day(self, auth_enabled, client, launched, clock):
        assert start(client).status_code == 202
        # The first request finished (its row is no longer queued) -- the day's run is still used.
        clock.now = NOW + timedelta(minutes=30)
        _finish_all(client)

        second = start(client)

        assert second.status_code == 429 and second.json()["error"]["code"] == "DAILY_LIMIT"
        clock.now = NOW + timedelta(days=1)
        assert start(client).status_code == 202

    def test_a_manual_run_may_start_in_the_nightly_window(self, auth_enabled, client, launched, clock):
        clock.now = datetime(2026, 12, 16, 23, 30, tzinfo=timezone.utc)  # 01:30 SAST

        assert start(client).status_code == 202

    def test_no_second_run_while_one_holds_the_lock(self, auth_enabled, client, launched):
        FakeLock.held = True

        response = start(client)

        assert response.status_code == 409 and response.json()["error"]["code"] == "RUN_IN_PROGRESS"
        assert launched == []

    def test_no_second_request_while_one_is_queued_or_waiting_to_retry(self, auth_enabled, client, factory, clock):
        add_run(factory, STATUS_FAILED, "manual", NOW - timedelta(days=1), requested_by="ic-2", attempt=1,
                next_retry_at=NOW + timedelta(minutes=5))

        response = start(client)

        assert response.status_code == 409 and response.json()["error"]["code"] == "RUN_IN_PROGRESS"

    def test_the_run_detail_shows_every_attempt_of_the_request(self, client, factory):
        add_run(factory, STATUS_FAILED, "manual", NOW, requested_by="ic-1", request_reason="why", attempt=1,
                failed_stage="forecasting", error="boom")
        add_run(factory, "running", "manual", NOW + timedelta(minutes=10), requested_by="ic-1", attempt=2,
                retry_of_run_id=1, stage_statuses="staging=succeeded")

        body = client.get(f"{PREFIX}/pipeline-runs/1").json()

        manual = body["manual"]
        assert (manual["state"], manual["request_run_id"], manual["latest_run_id"]) == ("running", 1, 2)
        assert [a["attempt"] for a in manual["attempts"]] == [1, 2]
        assert manual["attempts"][0]["error"] == "boom"
        assert manual["latest_stages"] == [{"name": "staging", "status": "succeeded"}]
        assert client.get(f"{PREFIX}/pipeline-runs/2").json()["manual"]["request_run_id"] == 1

    def test_the_latest_run_carries_the_request_so_the_page_can_poll_it(self, client, factory):
        add_run(factory, STATUS_FAILED, "manual", NOW, requested_by="ic-1", attempt=1,
                next_retry_at=NOW + timedelta(minutes=10))

        manual = client.get(f"{PREFIX}/pipeline-runs/latest").json()["manual"]

        assert (manual["state"], manual["attempts_made"]) == ("retrying", 1)

    def test_a_quarterly_run_has_no_manual_section(self, client, factory):
        add_run(factory, STATUS_SUCCEEDED, "quarterly", NOW)

        assert client.get(f"{PREFIX}/pipeline-runs/1").json()["manual"] is None

    def test_the_preview_counts_eligible_and_protected_material_plants(self, client, factory, clock, monkeypatch):
        monkeypatch.setattr(api, "_schedule_policy", lambda: POLICY)
        add_run(factory, STATUS_SUCCEEDED, "quarterly", datetime(2026, 12, 1, 20, tzinfo=timezone.utc),
                finished_at=datetime(2026, 12, 1, 23, tzinfo=timezone.utc))
        with factory() as session:
            for material, status in (("P", "PENDING_APPROVAL"), ("R", "SENT_BACK"), ("H", "HELD"),
                                     ("W", "SAP_EXECUTION_PENDING"), ("F1", "READY_FOR_REVIEW"),
                                     ("F2", "REJECTED")):
                seed(session, material, status)
            seed(session, "E", "SAP_EXECUTED", handed_over_days_ago=1)
        clock.now = datetime.combine(TODAY, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)

        body = client.get(f"{PREFIX}/pipeline-runs/manual-preview").json()

        assert body["protected_breakdown"] == {"pending_approval": 1, "returned": 1, "held": 1,
                                               "approved_awaiting_sap": 1, "in_sap_adoption": 1}
        assert (body["protected_material_plants"], body["eligible_material_plants"]) == (5, 2)
        assert body["last_successful_run_at"].startswith("2026-12-01T23:00")
        assert body["can_start"] is True and body["max_attempts"] == 4

    def test_the_preview_warns_when_the_quarterly_run_is_close(self, client, clock, monkeypatch):
        monkeypatch.setattr(api, "_schedule_policy", lambda: POLICY)
        clock.now = datetime(2027, 2, 25, 10, tzinfo=timezone.utc)

        body = client.get(f"{PREFIX}/pipeline-runs/manual-preview").json()

        assert body["next_quarterly_run_on"] == "2027-03-01" and body["days_until_next_quarterly"] == 4
        assert "01 Mar 2027" in body["quarterly_warning"]

    def test_the_preview_says_when_a_run_now_counts_for_the_quarter(self, client, clock, monkeypatch):
        monkeypatch.setattr(api, "_schedule_policy", lambda: POLICY)
        clock.now = datetime(2027, 3, 3, 10, tzinfo=timezone.utc)  # inside the catch-up, quarter not run yet

        body = client.get(f"{PREFIX}/pipeline-runs/manual-preview").json()

        assert body["counts_for_current_quarter"] is True and body["quarterly_warning"] is None

    def test_a_quiet_night_neither_warns_nor_blocks(self, client, clock, monkeypatch):
        monkeypatch.setattr(api, "_schedule_policy", lambda: POLICY)
        for hour in (20, 23, 0, 1):  # 22:00-04:00 SAST
            clock.now = datetime(2026, 12, 16, hour, 30, tzinfo=timezone.utc)

            body = client.get(f"{PREFIX}/pipeline-runs/manual-preview").json()

            assert body["can_start"] is True and body["blocked_code"] is None
            assert body["nightly_warning"] is None
            assert body["nightly_window"] == "20:00-02:00 UTC"

    def test_a_run_going_in_the_nightly_window_says_rebuild_after_four(self, client, clock, monkeypatch):
        monkeypatch.setattr(api, "_schedule_policy", lambda: POLICY)
        FakeLock.held = True
        clock.now = datetime(2026, 12, 16, 21, tzinfo=timezone.utc)  # 23:00 SAST

        body = client.get(f"{PREFIX}/pipeline-runs/manual-preview").json()

        message = "The nightly rebuild is running (22:00 to 04:00 SAST). You can rebuild after 04:00 SAST, once it has finished."
        assert body["nightly_warning"] == message
        assert body["can_start"] is False and body["blocked_code"] == "RUN_IN_PROGRESS"
        assert body["blocked_reason"] == message

    def test_the_preview_has_no_nightly_warning_in_the_day(self, client, clock, monkeypatch):
        monkeypatch.setattr(api, "_schedule_policy", lambda: POLICY)
        for hour in (2, 10, 19):  # 04:00, 12:00 and 21:00 SAST
            clock.now = datetime(2026, 12, 16, hour, tzinfo=timezone.utc)

            assert client.get(f"{PREFIX}/pipeline-runs/manual-preview").json()["nightly_warning"] is None

    def test_the_preview_says_why_a_run_cannot_start(self, client, clock, monkeypatch):
        monkeypatch.setattr(api, "_schedule_policy", lambda: POLICY)
        FakeLock.held = True

        body = client.get(f"{PREFIX}/pipeline-runs/manual-preview").json()

        assert body["can_start"] is False and body["blocked_code"] == "RUN_IN_PROGRESS"


def _finish_all(client) -> None:
    """Mark every queued request as having run (the launcher is a stub in these tests)."""
    from app.api.i7.deps import get_session as dep

    gen = client.app.dependency_overrides[dep]()
    session = next(gen)
    for row in session.execute(select(PipelineRun).where(PipelineRun.status == STATUS_QUEUED)).scalars():
        row.status = STATUS_SUCCEEDED
    session.commit()
    gen.close()
