"""The Consumption (12M) figures the three recommendation lists show, and the Issues row of the detail chart.

The rules are the conversion rules' own: quantity floored at zero per month, issues netted and floored over the
window as a whole, a month "used" only when its net quantity is above zero.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i7 import recommendations as api
from app.initiatives.i7.consumption_summary import (
    StagedMonth,
    monthly_issue_counts,
    summarise,
    window_consumption_for,
    window_start_for,
)
from app.models.i7_recommendation import Recommendation
from app.models.i7_staging import StagedConsumption, StagedMaterial, StagedMaterialPlant


def month(year, month_, quantity, issues=1, reversals=0, unit="EA"):
    return StagedMonth(date(year, month_, 1), Decimal(quantity), issues, reversals, unit)


# --- The rules ------------------------------------------------------------------------------------


def test_the_window_is_the_twelve_months_ending_with_the_end_month():
    assert window_start_for(date(2026, 8, 1)) == date(2025, 9, 1)
    assert window_start_for(date(2026, 8, 17), 24) == date(2024, 9, 1)


def test_quantity_issues_and_months_used_count_only_the_window():
    result = summarise(
        [
            month(2025, 8, "40", issues=3),  # before the window: decides nothing but last used
            month(2025, 9, "10", issues=2),
            month(2026, 2, "5", issues=1),
            month(2026, 9, "99", issues=9),  # after the end: ignored
        ],
        window_end=date(2026, 8, 1),
    )
    assert result.window_start == date(2025, 9, 1) and result.window_end == date(2026, 8, 1)
    assert result.quantity == Decimal(15)
    assert result.issue_count == 3
    assert result.months_with_use == 2
    assert result.last_used == date(2026, 2, 1)
    assert result.unit_of_measure == "EA"


def test_a_month_netted_below_zero_adds_no_quantity_and_is_not_a_month_used():
    result = summarise(
        [month(2026, 1, "8", issues=2), month(2026, 2, "-3", issues=0, reversals=1)],
        window_end=date(2026, 8, 1),
    )
    assert result.quantity == Decimal(8)
    assert result.months_with_use == 1
    assert result.issue_count == 1  # 2 issues - 1 reversal, over the window


def test_issues_are_floored_at_zero_over_the_window_as_a_whole():
    result = summarise([month(2026, 1, "0", issues=0, reversals=2)], window_end=date(2026, 8, 1))
    assert result.issue_count == 0


def test_no_use_in_the_window_still_says_when_it_was_last_used():
    result = summarise([month(2024, 3, "2")], window_end=date(2026, 8, 1))
    assert result.quantity == 0 and result.months_with_use == 0 and result.issue_count == 0
    assert result.last_used == date(2024, 3, 1)


def test_nothing_staged_is_zero_use_and_never_used():
    result = summarise([], window_end=date(2026, 8, 1))
    assert result.quantity == 0 and result.issue_count == 0 and result.months_with_use == 0
    assert result.last_used is None and result.unit_of_measure is None


def test_monthly_issue_counts_net_reversals_and_floor_each_month():
    counts = monthly_issue_counts([month(2026, 1, "4", issues=3, reversals=1), month(2026, 2, "-1", issues=0, reversals=2)])
    assert counts == {date(2026, 1, 1): 2, date(2026, 2, 1): 0}


# --- Over the database ---------------------------------------------------------------------------


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (Recommendation, StagedConsumption, StagedMaterial, StagedMaterialPlant):
        copy = model.__table__.to_metadata(metadata)
        copy.indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def staged(material, period, quantity, issues=1, reversals=0, plant="1300"):
    return StagedConsumption(
        sap_material_number=material, sap_plant_code=plant, period=period, quantity=Decimal(quantity),
        issue_count=issues, reversal_count=reversals, unit_of_measure="EA", staging_run_id=1, source_table="n_mseg",
    )


def recommendation(material, plant="1300"):
    return Recommendation(
        recommendation_id=f"REC-{material}-{plant}", sap_material_number=material, sap_plant_code=plant,
        feature_run_id=1, forecast_run_id=1, inventory_run_id=1, oar_run_id=1, policy_id="p",
        policy_version=1, formula_version="f", status="READY_FOR_REVIEW", impact_status="X",
        generated_at=datetime(2026, 10, 14, tzinfo=timezone.utc),
    )


def test_one_query_answers_every_key_and_keeps_plants_apart(db):
    db.add_all([
        staged("M1", date(2025, 3, 1), "7", issues=2),
        staged("M1", date(2025, 3, 1), "100", issues=5, plant="1500"),  # same material, other plant
        staged("M2", date(2024, 6, 1), "1"),
    ])
    db.commit()
    found = window_consumption_for(db, [("M1", "1300"), ("M2", "1300"), ("M3", "1300")], window_end=date(2025, 12, 1))
    assert found[("M1", "1300")].quantity == 7 and found[("M1", "1300")].issue_count == 2
    assert found[("M2", "1300")].quantity == 0 and found[("M2", "1300")].last_used == date(2024, 6, 1)
    assert found[("M3", "1300")].quantity == 0 and found[("M3", "1300")].last_used is None


def test_the_list_rows_carry_the_latest_twelve_months_up_to_the_demand_window_end(db):
    rows = [recommendation("M1"), recommendation("M2")]
    db.add_all([
        *rows,
        staged("M1", date(2024, 12, 1), "50", issues=4),  # 13 months before the end: outside
        staged("M1", date(2025, 2, 1), "10", issues=2),
        staged("M1", date(2025, 11, 1), "6", issues=1),
        staged("OTHER", date(2024, 1, 1), "1"),
        staged("OTHER", date(2025, 12, 1), "1"),  # the extract's window ends Dec 2025
    ])
    db.commit()
    consumption = api._consumption_12m_for(db, rows)
    m1 = consumption[("M1", "1300")]
    assert (m1.window_start, m1.window_end) == ("2025-01", "2025-12")
    assert (m1.quantity, m1.issue_count, m1.months_with_use, m1.last_used) == (Decimal(16), 3, 2, "2025-11")
    assert m1.unit_of_measure == "EA"
    m2 = consumption[("M2", "1300")]
    assert (m2.quantity, m2.issue_count, m2.months_with_use, m2.last_used) == (Decimal(0), 0, 0, None)


def test_no_staged_consumption_at_all_gives_no_figures(db):
    rows = [recommendation("M1")]
    db.add_all(rows)
    db.commit()
    assert api._consumption_12m_for(db, rows) == {}


def test_the_detail_history_carries_each_months_issue_count(db):
    db.add_all([
        recommendation("M1"),
        staged("M1", date(2025, 3, 1), "10", issues=3, reversals=1),
        staged("M1", date(2025, 5, 1), "-2", issues=0, reversals=1),
        staged("OTHER", date(2025, 1, 1), "1"),
        staged("OTHER", date(2025, 6, 1), "1"),
    ])
    db.commit()
    entries = api.get_recommendation("REC-M1-1300", db).demand.consumption_history
    by_month = {e.period.month: e.issue_count for e in entries}
    assert by_month == {1: 0, 2: 0, 3: 2, 4: 0, 5: 0, 6: 0}
