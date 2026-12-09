"""The I07 pipeline timer: a full run once a quarter, frozen in between.

Offline: an in-memory SQLite database holding only ``i7_pipeline_run`` and
``ingestion_run``, a fixed clock, and a fake runner standing in for
``watch.run_now`` -- the real pipeline is never started, nothing here can
launch a run.

Due dates 1 Mar / 1 Jun / 1 Sep / 1 Dec; slots 20:00, 22:00 and 00:00 UTC. The
run of 1 December is frozen until 1 March: nothing in between reruns it,
whatever the SAP data does.
"""

from __future__ import annotations

import threading
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.initiatives.i7 import pipeline_scheduler as scheduler
from app.initiatives.i7.pipeline_scheduler import (
    InvalidScheduleError,
    SchedulePolicy,
    open_slot,
    tick,
)
from app.models.base import Base
from app.models.i7_pipeline import STATUS_ABANDONED, STATUS_FAILED, STATUS_RUNNING, STATUS_SUCCEEDED, PipelineRun
from app.models.ingestion import IngestionRun

UTC = timezone.utc
DAY = datetime(2026, 12, 1, tzinfo=UTC)  # a due date


def at(hour: int, minute: int = 0, *, day: int = 0) -> datetime:
    return DAY + timedelta(days=day, hours=hour, minutes=minute)


def on(month: int, day: int, hour: int = 20, minute: int = 5, *, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


POLICY = SchedulePolicy(hour_utc=20, retries=2, interval_seconds=300, initial_delay_seconds=0)


def settings(**overrides):
    base = dict(
        i7_pipeline_watch_enabled=True,
        i7_pipeline_nightly_hour_utc=20,
        i7_pipeline_retries=2,
        i7_pipeline_check_interval_seconds=300,
        i7_pipeline_initial_delay_seconds=120,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[PipelineRun.__table__, IngestionRun.__table__])
    return sessionmaker(bind=engine)


def load(factory, table="raw_marc") -> None:
    """A raw-layer load: SAP data arriving."""
    with factory() as session:
        session.add(
            IngestionRun(
                source_file="MARC.csv", target_table=table, row_count=1, status="succeeded",
                started_at=at(1), finished_at=at(1),
            )
        )
        session.commit()


def add_run(factory, status, when, *, reason="quarterly") -> None:
    with factory() as session:
        session.add(PipelineRun(status=status, trigger_reason=reason, source_fingerprint="fp", started_at=when))
        session.commit()


class Runner:
    """Stands in for ``watch.run_now``. Records a pipeline run row the way
    the orchestrator would, so later ticks see it."""

    def __init__(self, factory, status=STATUS_SUCCEEDED, when=None) -> None:
        self.factory, self.status, self.when = factory, status, when
        self.calls: list[str] = []

    def __call__(self, reason: str) -> str:
        self.calls.append(reason)
        add_run(self.factory, self.status, self.when or at(20, 1), reason=reason)
        return "ran"


def go(factory, runner, now, policy=POLICY) -> str:
    return tick(policy, session_factory=factory, runner=runner, now=now)


# --- settings -------------------------------------------------------------


def test_disabled_starts_nothing(factory) -> None:
    stop = threading.Event()
    assert scheduler.start(stop, settings(i7_pipeline_watch_enabled=False)) is None


def test_the_defaults() -> None:
    from app.core.config import Settings

    s = Settings(_env_file=None)
    assert (s.i7_pipeline_watch_enabled, s.i7_pipeline_nightly_hour_utc, s.i7_pipeline_retries) == (False, 20, 2)
    assert (s.i7_pipeline_quarterly_months, s.i7_pipeline_quarterly_day, s.i7_pipeline_quarterly_catchup_days) == (
        "3,6,9,12", 1, 7
    )
    assert not hasattr(s, "i7_pipeline_cadence")  # the data-change trigger is gone, not switched off


def test_valid_settings_become_a_policy() -> None:
    policy = SchedulePolicy.from_settings(settings())
    assert policy == SchedulePolicy(20, 2, 300, 120)
    assert (policy.quarterly_months, policy.quarterly_day, policy.quarterly_catchup_days) == ((3, 6, 9, 12), 1, 7)


def test_quarterly_months_are_read_from_the_setting() -> None:
    policy = SchedulePolicy.from_settings(settings(i7_pipeline_quarterly_months=" 12, 3 ,6,9 "))
    assert policy.quarterly_months == (3, 6, 9, 12)


@pytest.mark.parametrize(
    "bad",
    [
        {"i7_pipeline_nightly_hour_utc": 24},
        {"i7_pipeline_nightly_hour_utc": -1},
        {"i7_pipeline_retries": -1},
        {"i7_pipeline_retries": 9},
        {"i7_pipeline_check_interval_seconds": 1},
        {"i7_pipeline_check_interval_seconds": 7200},
        {"i7_pipeline_initial_delay_seconds": -5},
        {"i7_pipeline_quarterly_months": ""},
        {"i7_pipeline_quarterly_months": "3,13"},
        {"i7_pipeline_quarterly_months": "march"},
        {"i7_pipeline_quarterly_months": "6,12"},  # the report quarters need exactly four
        {"i7_pipeline_quarterly_months": "1,3,6,9,12"},
        {"i7_pipeline_quarterly_day": 0},
        {"i7_pipeline_quarterly_day": 31},
        {"i7_pipeline_quarterly_catchup_days": 0},
    ],
)
def test_invalid_settings_are_refused(bad) -> None:
    with pytest.raises(InvalidScheduleError):
        SchedulePolicy.from_settings(settings(**bad))


def test_invalid_settings_leave_the_timer_off_without_raising() -> None:
    assert scheduler.start(threading.Event(), settings(i7_pipeline_retries=99)) is None


# --- slots ----------------------------------------------------------------


def test_slots_open_at_the_hour_and_every_two_hours_for_an_hour() -> None:
    assert open_slot(at(19, 59), POLICY) is None
    assert open_slot(at(20, 0), POLICY) == at(20)
    assert open_slot(at(20, 59), POLICY) == at(20)
    assert open_slot(at(21, 0), POLICY) is None
    assert open_slot(at(22, 30), POLICY) == at(22)
    assert open_slot(at(12), POLICY) is None


def test_the_last_retry_slot_runs_past_midnight() -> None:
    assert open_slot(at(0, 10, day=1), POLICY) == at(24)  # yesterday's third slot


def test_no_retries_means_one_slot() -> None:
    one = SchedulePolicy(20, 0, 300, 0)
    assert open_slot(at(20, 5), one) == at(20)
    assert open_slot(at(22, 5), one) is None


def test_a_naive_time_is_refused() -> None:
    with pytest.raises(ValueError):
        open_slot(datetime(2026, 12, 1, 20), POLICY)


# --- due dates ------------------------------------------------------------


@pytest.mark.parametrize(
    ("today", "latest", "following"),
    [
        (date(2026, 12, 1), date(2026, 12, 1), date(2027, 3, 1)),
        (date(2026, 11, 30), date(2026, 9, 1), date(2026, 12, 1)),
        (date(2027, 1, 15), date(2026, 12, 1), date(2027, 3, 1)),
        (date(2027, 3, 1), date(2027, 3, 1), date(2027, 6, 1)),
    ],
)
def test_due_dates(today, latest, following) -> None:
    assert scheduler.latest_due_date(today, POLICY) == latest
    assert scheduler.next_due_date(today, POLICY) == following


# --- when it runs ---------------------------------------------------------


def test_outside_a_slot_nothing_is_read_or_run(factory) -> None:
    load(factory)
    runner = Runner(factory)
    assert go(factory, runner, at(14)) == "no slot open"
    assert runner.calls == []


def test_it_runs_on_the_due_date_even_when_the_data_is_unchanged(factory) -> None:
    load(factory)
    add_run(factory, STATUS_SUCCEEDED, on(9, 1, 20, 1))  # last quarter's run, over this same data
    runner = Runner(factory)
    assert go(factory, runner, at(20, 5)) == "ran"
    assert runner.calls == ["quarterly"]


def test_results_stay_frozen_until_the_next_due_date_even_when_sap_data_changes(factory) -> None:
    load(factory)
    runner = Runner(factory)
    assert go(factory, runner, at(20, 5)) == "ran"
    load(factory, "raw_mseg")  # SAP data changes the next day: no rebuild
    for later in (at(20, 10), at(22, 5), at(0, 5, day=1), at(20, 5, day=1), on(1, 15, year=2027), on(2, 28, year=2027)):
        out = go(factory, runner, later)
        assert out.startswith("no run") and "frozen until" in out and "01 Mar 2027" in out
    assert len(runner.calls) == 1
    # 1 March: the next quarter's run.
    runner.when = on(3, 1, 20, 6, year=2027)
    assert go(factory, runner, on(3, 1, year=2027)) == "ran"
    assert len(runner.calls) == 2


def test_nothing_runs_between_due_dates(factory) -> None:
    load(factory)
    runner = Runner(factory)
    assert go(factory, runner, on(11, 15)) == "no run: results frozen until the next quarterly run on 01 Dec 2026"
    assert runner.calls == []


def test_a_run_before_the_due_date_does_not_count_for_the_quarter(factory) -> None:
    load(factory)
    add_run(factory, STATUS_SUCCEEDED, on(11, 28, 10), reason="manual")
    runner = Runner(factory)
    assert go(factory, runner, at(20, 5)) == "ran"


def test_a_missed_due_date_is_caught_up_within_the_window_only(factory) -> None:
    load(factory)
    runner = Runner(factory, when=on(12, 3, 20, 6))
    assert go(factory, runner, on(12, 3)) == "ran"  # the app was down on 1 and 2 December

    with factory() as session:
        session.query(PipelineRun).delete()
        session.commit()
    late = Runner(factory)
    out = go(factory, late, on(12, 8))  # 7 days after 1 December: the window has closed
    assert "frozen until the next quarterly run on 01 Mar 2027" in out
    assert late.calls == []


def test_no_data_at_all_runs_nothing(factory) -> None:
    runner = Runner(factory)
    assert "no successful load" in go(factory, runner, at(20, 5))
    assert runner.calls == []


def test_many_ticks_in_one_slot_start_one_run(factory) -> None:
    load(factory)
    runner = Runner(factory, STATUS_RUNNING)
    results = [go(factory, runner, at(20, m)) for m in range(5, 55, 5)]
    assert len(runner.calls) == 1
    assert all(r.startswith("a run already started") for r in results[1:])


# --- retries --------------------------------------------------------------


def test_a_failed_run_is_retried_in_the_next_slots_then_stops_until_next_quarter(factory) -> None:
    load(factory)
    runner = Runner(factory, STATUS_FAILED, at(20, 6))
    assert go(factory, runner, at(20, 5)) == "ran"
    assert go(factory, runner, at(20, 30)).startswith("a run already started")
    assert go(factory, runner, at(21, 30)) == "no slot open"
    runner.when = at(22, 6)
    assert go(factory, runner, at(22, 5)) == "ran"
    runner.when = at(0, 6, day=1)
    assert go(factory, runner, at(0, 5, day=1)) == "ran"
    assert "retries exhausted (3/3 attempts for the quarterly run due 01 Dec 2026)" in go(factory, runner, at(20, 5, day=1))
    assert len(runner.calls) == 3
    runner.status, runner.when = STATUS_SUCCEEDED, on(3, 1, 20, 6, year=2027)
    assert go(factory, runner, on(3, 1, year=2027)) == "ran"  # a new quarter starts fresh


def test_an_interrupted_run_counts_and_is_retried(factory) -> None:
    """A killed run is left 'running' until the next lock-holder abandons it."""
    load(factory)
    add_run(factory, STATUS_RUNNING, at(20, 6))  # the process died; the row says running
    runner = Runner(factory, STATUS_FAILED, at(22, 6))
    assert go(factory, runner, at(22, 5)) == "ran"


def test_abandoned_and_failed_runs_both_count_against_the_due_date(factory) -> None:
    load(factory)
    add_run(factory, STATUS_FAILED, at(20, 6))
    add_run(factory, STATUS_ABANDONED, at(22, 6))
    add_run(factory, STATUS_FAILED, at(0, 6, day=1))  # 3 attempts = 1 + 2 retries
    runner = Runner(factory)
    assert "retries exhausted (3/3" in go(factory, runner, at(20, 5, day=1))
    assert runner.calls == []


def test_zero_retries_tries_each_due_date_once(factory) -> None:
    load(factory)
    add_run(factory, STATUS_FAILED, at(20, 6))
    one = SchedulePolicy(20, 0, 300, 0)
    assert go(factory, Runner(factory), at(20, 30), one).startswith("a run already started")
    assert "retries exhausted (1/1" in go(factory, Runner(factory), at(20, 5, day=1), one)


def test_state_survives_a_restart_because_it_lives_in_the_database(factory) -> None:
    load(factory)
    add_run(factory, STATUS_FAILED, at(20, 6))
    add_run(factory, STATUS_FAILED, at(22, 6))
    # "Restart": nothing from the earlier process exists -- a new factory over the same engine.
    reborn = sessionmaker(bind=factory.kw["bind"])
    runner = Runner(reborn, STATUS_FAILED, at(0, 6, day=1))
    assert go(reborn, runner, at(0, 5, day=1)) == "ran"  # the third and last attempt
    assert "retries exhausted" in go(reborn, runner, at(20, 5, day=1))


# --- concurrency and failures ---------------------------------------------


def test_two_instances_ticking_together_start_one_run(factory) -> None:
    load(factory)
    a, b = Runner(factory, STATUS_RUNNING), Runner(factory, STATUS_RUNNING)
    go(factory, a, at(20, 5))
    go(factory, b, at(20, 5))
    assert len(a.calls) + len(b.calls) == 1


def test_a_busy_lock_is_passed_through_not_treated_as_a_failure(factory) -> None:
    """A manual run holds the lock: the orchestrator says so and the tick ends quietly."""
    load(factory)
    out = go(factory, lambda reason: "skipped: another I07 pipeline run holds the lock", at(20, 5))
    assert out.startswith("skipped")


def test_a_manual_run_started_in_the_slot_is_not_overlapped(factory) -> None:
    load(factory)
    add_run(factory, STATUS_RUNNING, at(20, 2), reason="manual")
    runner = Runner(factory)
    assert go(factory, runner, at(20, 5)).startswith("a run already started")
    assert runner.calls == []


def test_a_database_failure_in_one_tick_does_not_raise(factory) -> None:
    def broken():
        raise RuntimeError("connection reset")

    runner = Runner(factory)
    out = tick(POLICY, session_factory=broken, runner=runner, now=at(20, 5))
    assert out.startswith("check failed: RuntimeError")
    assert runner.calls == []


def test_runs_are_recorded_with_the_quarterly_reason(factory) -> None:
    load(factory)
    go(factory, Runner(factory), at(20, 5))
    with factory() as session:
        assert session.scalars(select(PipelineRun.trigger_reason)).all() == ["quarterly"]


# --- the loop -------------------------------------------------------------


def test_the_loop_stops_at_once_when_asked(factory) -> None:
    stop = threading.Event()
    stop.set()
    runner = Runner(factory)
    scheduler.run_loop(stop, POLICY, session_factory=factory, runner=runner)  # returns, does not hang
    assert runner.calls == []


def test_the_loop_survives_a_failing_tick_and_stops(factory) -> None:
    load(factory)
    stop = threading.Event()
    ticks: list[int] = []

    def runner(reason: str) -> str:
        ticks.append(1)
        stop.set()
        raise RuntimeError("boom")  # the loop must absorb it

    quick = SchedulePolicy(20, 2, 5, 0)
    scheduler.run_loop(stop, quick, session_factory=factory, runner=runner, clock=lambda: at(20, 5))
    assert ticks == [1]


def test_start_creates_a_daemon_thread_only_when_enabled(factory, monkeypatch) -> None:
    monkeypatch.setattr("app.core.db.get_sessionmaker", lambda: factory)
    stop = threading.Event()
    stop.set()  # the thread exits immediately
    thread = scheduler.start(stop, settings(i7_pipeline_initial_delay_seconds=0))
    assert thread is not None and thread.daemon and thread.name == "i7-pipeline-nightly"
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_start_runs_the_pipeline_unconditionally_not_on_a_data_change(factory, monkeypatch) -> None:
    captured = {}

    class FakeThread:
        def __init__(self, *, target, args, kwargs, name, daemon) -> None:
            captured.update(kwargs)

        def start(self) -> None:
            pass

    monkeypatch.setattr("app.core.db.get_sessionmaker", lambda: factory)
    monkeypatch.setattr(scheduler, "threading", SimpleNamespace(Thread=FakeThread))
    scheduler.start(threading.Event(), settings())
    assert captured["runner"].__name__ == "run_now"


def test_start_up_never_runs_a_pipeline_by_itself(factory, monkeypatch) -> None:
    """Enabling the timer outside any slot must not run anything."""
    load(factory)
    runner = Runner(factory)
    monkeypatch.setattr("app.core.db.get_sessionmaker", lambda: factory)
    stop = threading.Event()
    quick = SchedulePolicy(20, 2, 5, 0)
    t = threading.Thread(
        target=scheduler.run_loop, args=(stop, quick),
        kwargs=dict(session_factory=factory, runner=runner, clock=lambda: at(9)), daemon=True,
    )
    t.start()
    stop.set()
    t.join(timeout=5)
    assert runner.calls == []


# --- application wiring ---------------------------------------------------


def test_the_application_only_starts_the_timer_when_the_flag_is_on() -> None:
    import inspect

    import app.main

    source = inspect.getsource(app.main)
    assert "pipeline_scheduler.start(stop, settings)" in source
    gate = source.index("i7_pipeline_watch_enabled")
    assert gate < source.index("pipeline_scheduler.start")
    # main still never names the runner or the orchestrator itself.
    assert "run_now" not in source and "run_pipeline" not in source


def test_the_data_change_trigger_is_gone() -> None:
    from app.initiatives.i7 import pipeline, watch

    for name in ("should_run", "check_and_run", "TriggerDecision"):
        assert not hasattr(watch, name)
    assert not hasattr(pipeline, "last_successful_fingerprint")
    assert not hasattr(scheduler, "attempts_used")
