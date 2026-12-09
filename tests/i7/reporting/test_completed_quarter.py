"""A completed quarter with three populated months -- the one thing the shared database cannot show yet.

Today the shared database holds October's recommendations only, so the monthly charts, the trend and the quarter-end
position cannot be seen for a *finished* quarter there. These tests build that quarter -- Q4 2026, 1 Sep - 30 Nov on the
pipeline cycle -- **synthetically, inside an isolated in-memory database that exists only for the test** (never the
shared one, and no historical recommendation is ever invented anywhere else), run the real generator against it as of
the day after quarter-end (1 Dec, the next run date), and check what each part of the report says. The month-end
snapshots are captured by the real capture code with an injected date, exactly as the nightly job would have on 2 Oct,
2 Nov and 2 Dec.
"""

from __future__ import annotations

from datetime import date
from io import BytesIO

import pytest
from openpyxl import load_workbook

from app.initiatives.i7.reporting import snapshots
from app.initiatives.i7.reporting.report_export import build_quarterly_report_workbook
from app.initiatives.i7.reporting.service import generate_quarterly_report
from app.schemas.i7.reports import AvailabilityStatus, PeriodStatus
from tests.i7.reporting.quarterly_fixtures import (
    NOV, OCT, at, consumed, ledger_event, make_factory, rec, stub_stockout,
)

SEP = date(2026, 9, 1)
DEC_1 = date(2026, 12, 1)  # the day after Q4 2026 (Sep-Nov) ends: the next run date
SEP_20 = date(2026, 9, 20)


def seed_q4_2026_cycle(session) -> None:
    """Three populated months of synthetic Q4 2026 on the pipeline cycle (Sep, Oct, Nov) -- the shared
    ``seed_q4_2026`` shape, one month earlier, so all three months are inside the one quarter."""
    session.add_all([
        # September: run 1
        rec("A", at(2026, 9, 10), run=1), rec("B", at(2026, 9, 10), run=1, status="PENDING_APPROVAL"),
        rec("C", at(2026, 9, 12), run=1),
        # October: run 2 (A is re-recommended; D is new)
        rec("A", at(2026, 10, 12), run=2, rec_rop=15), rec("D", at(2026, 10, 12), run=2, plant="1500"),
        # November: run 3
        rec("A", at(2026, 11, 8), run=3, rec_rop=18), rec("E", at(2026, 11, 9), run=3, status="APPROVED"),
    ])
    session.add_all([consumed(m, month) for month in (SEP, OCT, NOV) for m in ("A", "B", "C")])
    session.add_all([
        ledger_event("REC-B-1300-1", "SUBMIT", at(2026, 9, 20)),
        ledger_event("REC-E-1300-3", "APPROVE", at(2026, 11, 12), actor="u2", new_status="APPROVED"),
    ])
    session.commit()


@pytest.fixture
def session():
    factory = make_factory()
    with factory() as s:
        seed_q4_2026_cycle(s)
        yield s


def row(management, key):
    return next(r for r in management.monthly_activity.rows if r.key == key)


def capture_month_ends(session, monkeypatch) -> None:
    """What the nightly job would have saved: each month, captured in the first days of the next."""
    for month, captured_on, usage_built in (
        (SEP, date(2026, 10, 2), date(2026, 9, 28)),
        (OCT, date(2026, 11, 2), date(2026, 10, 30)),
        (NOV, date(2026, 12, 2), date(2026, 11, 28)),
    ):
        stub_stockout(monkeypatch, usage_built, at_risk=5, evaluated=50, insufficient=2)
        snapshots.capture_month(session, month, today=captured_on)


# --- the monthly charts, from three populated months ------------------------------------------


@pytest.fixture(autouse=True)
def _stockout(monkeypatch):
    stub_stockout(monkeypatch)


def test_every_month_of_the_completed_quarter_has_its_own_activity(session):
    report = generate_quarterly_report(session, "Q4 2026", today=DEC_1)
    management = report.management

    assert management.period.status is PeriodStatus.COMPLETE
    assert [(m.label, m.state, m.has_consumption_data, m.usable) for m in management.period.months] == [
        ("Sep 2026", "ended", True, True), ("Oct 2026", "ended", True, True), ("Nov 2026", "ended", True, True),
    ]

    generated = row(management, "recommendations_generated")
    assert generated.months == [3, 2, 2]  # Sep: A, B, C   Oct: A, D   Nov: A, E
    assert generated.quarter_total == 7 and generated.reconciles is True
    assert row(management, "submitted_for_approval").months == [1, 0, 0]
    assert row(management, "approval_decisions").months == [0, 0, 1]
    # 7 recommendations were generated (the activity row above), but A was regenerated each month: the report counts
    # each material-plant once, by its latest recommendation in the quarter -- A, B, C, D, E.
    assert report.recommendations.total == 5
    assert management.status_distribution.total == 5 and management.status_distribution.measured_on == DEC_1


def test_the_same_data_read_in_the_middle_of_the_quarter_is_an_in_progress_report(session):
    management = generate_quarterly_report(session, "Q4 2026", today=SEP_20).management
    assert management.period.status is PeriodStatus.IN_PROGRESS
    assert management.period.cutoff == SEP_20
    assert [m.state for m in management.period.months] == ["in_progress", "not_started", "not_started"]
    assert "still in progress" in management.period.note


# --- the trend and the quarter-end position, from saved month-end snapshots -------------------


def test_without_snapshots_the_completed_quarter_says_so_and_falls_back_to_a_current_calculation(session):
    management = generate_quarterly_report(session, "Q4 2026", today=DEC_1).management
    assert [p.state for p in management.trends.months] == ["MISSING"] * 3
    assert management.trends.quarter_end.status is AvailabilityStatus.NOT_AVAILABLE
    assert management.position_basis == "current_calculation"
    assert management.data_coverage.basis == "current_calculation"


def test_with_three_month_end_snapshots_the_trend_has_three_points_and_the_position_is_the_november_one(session, monkeypatch):
    capture_month_ends(session, monkeypatch)
    stub_stockout(monkeypatch, date(2026, 11, 28), at_risk=5, evaluated=50, insufficient=2)

    management = generate_quarterly_report(session, "Q4 2026", today=DEC_1).management

    assert [p.label for p in management.trends.months] == ["Sep 2026", "Oct 2026", "Nov 2026"]
    assert all(p.state != "MISSING" for p in management.trends.months)
    assert all(p.month_end_valid for p in management.trends.months)  # each captured within days of its month's end
    end = management.trends.quarter_end
    assert (end.status, end.label) == (AvailabilityStatus.AVAILABLE, "Nov 2026")
    assert management.position_basis == "snapshot"  # the cards and per-plant charts read the one saved measurement
    assert management.data_coverage.basis == "snapshot"
    assert any("Nov 2026 month-end snapshot" in w for w in management.data_coverage.warnings)


def test_snapshots_are_final_and_do_not_move_when_the_report_is_generated_again(session, monkeypatch):
    capture_month_ends(session, monkeypatch)
    first = generate_quarterly_report(session, "Q4 2026", today=DEC_1).management.trends.model_dump_json()
    second = generate_quarterly_report(session, "Q4 2026", today=DEC_1).management.trends.model_dump_json()
    assert first == second


# --- the export -------------------------------------------------------------------------------


def test_the_excel_export_of_the_completed_quarter_covers_the_whole_quarter(session, monkeypatch):
    capture_month_ends(session, monkeypatch)
    report = generate_quarterly_report(session, "Q4 2026", today=DEC_1)
    workbook = load_workbook(BytesIO(build_quarterly_report_workbook(report, session).getvalue()))
    meta = {row[0]: row[1] for row in workbook["Metadata"].iter_rows(values_only=True) if row and row[0]}
    assert (meta["Quarter"], meta["Period Start"], meta["Period End"]) == ("Q4 2026", "2026-09-01", "2026-11-30")
    assert "Chart: Activity in the quarter" in meta
