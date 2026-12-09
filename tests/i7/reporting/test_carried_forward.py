"""Recommendations carried forward into a quarter.

A material-plant in approval or waiting for SAP is protected: the next quarterly run does not regenerate it, so its only
recommendation is dated in an earlier quarter. The report must still count it in the quarter in which it is approved or
adopted -- and must not drag an item finished in an earlier quarter into later ones.

In-memory SQLite, synthetic rows only.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.initiatives.i7.reporting.kpi_definitions import newest_in_period_ids
from app.models.i7_recommendation import Recommendation, SapAdoptionResult
from tests.i7.reporting.quarterly_fixtures import at, ledger_event, make_factory, rec

Q1_START, Q2_START, Q2_END = date(2026, 12, 1), date(2027, 3, 1), date(2027, 6, 1)


@pytest.fixture
def factory():
    return make_factory()


def population(factory, start: date, end: date) -> set[str]:
    """``material@generated-date`` of every row the report counts for the period."""
    with factory() as session:
        rows = session.execute(
            select(Recommendation).where(Recommendation.id.in_(newest_in_period_ids(start, end)))
        ).scalars()
        return {f"{r.sap_material_number}@{r.generated_at:%Y-%m-%d}" for r in rows}


def add(factory, *rows) -> None:
    with factory() as session:
        session.add_all(rows)
        session.commit()


def adoption(material: str, status: str, finalised_on: date | None, *, run: int = 1) -> SapAdoptionResult:
    return SapAdoptionResult(
        recommendation_id=f"REC-{material}-1300-{run}", status=status, finalised_on=finalised_on,
        sap_material_number=material, sap_plant_code="1300",
    )


def test_an_item_waiting_for_sap_at_quarter_end_is_counted_in_the_next_quarter(factory):
    """The case: generated 10 Jan (Q1), handed to SAP, the 1 Mar run skips it, SAP adopts it in April."""
    add(factory, rec("A", at(2027, 1, 10), status="SAP_EXECUTION_PENDING"))
    add(factory, adoption("A", "ADOPTED", date(2027, 4, 10)))
    assert population(factory, Q1_START, Q2_START) == {"A@2027-01-10"}  # its own quarter
    assert population(factory, Q2_START, Q2_END) == {"A@2027-01-10"}  # and the quarter it was adopted in


def test_an_item_still_in_approval_is_carried_into_the_next_quarter(factory):
    add(factory, rec("B", at(2027, 1, 10), status="PENDING_APPROVAL"), rec("H", at(2027, 1, 10), status="HELD"))
    assert population(factory, Q2_START, Q2_END) == {"B@2027-01-10", "H@2027-01-10"}


def test_an_item_whose_sap_outcome_was_final_before_the_quarter_is_not_carried(factory):
    add(factory, rec("C", at(2027, 1, 10), status="SAP_EXECUTION_PENDING"))
    add(factory, adoption("C", "ADOPTED", date(2027, 2, 15)))  # adopted in Q1: Q1's, not Q2's
    assert population(factory, Q2_START, Q2_END) == set()


def test_an_item_waiting_for_sap_with_no_final_outcome_yet_is_carried(factory):
    add(factory, rec("D", at(2027, 1, 10), status="SAP_EXECUTION_PENDING"))
    add(factory, adoption("D", "UNKNOWN", None))
    assert population(factory, Q2_START, Q2_END) == {"D@2027-01-10"}


def test_an_item_decided_in_the_quarter_is_counted_there_even_once_it_left_approval(factory):
    """Rejected in April: no longer protected, but the decision belongs to Q2."""
    add(factory, rec("E", at(2027, 1, 10), status="REJECTED"), rec("F", at(2027, 1, 10), status="REJECTED"))
    add(factory, ledger_event("REC-E-1300-1", "REJECT", at(2027, 4, 2), new_status="REJECTED"))
    add(factory, ledger_event("REC-F-1300-1", "REJECT", at(2027, 2, 2), new_status="REJECTED"))  # decided in Q1
    assert population(factory, Q2_START, Q2_END) == {"E@2027-01-10"}


def test_a_regenerated_item_is_counted_once_with_its_new_row(factory):
    add(factory, rec("G", at(2027, 1, 10), status="PENDING_APPROVAL", run=1), rec("G", at(2027, 3, 1), run=2))
    assert population(factory, Q2_START, Q2_END) == {"G@2027-03-01"}


def test_a_finished_item_that_was_not_regenerated_is_not_carried(factory):
    add(factory, rec("K", at(2027, 1, 10), status="READY_FOR_REVIEW"), rec("L", at(2027, 1, 10), status="REJECTED"))
    assert population(factory, Q2_START, Q2_END) == set()


def test_only_the_newest_row_before_the_quarter_is_carried(factory):
    add(factory, rec("M", at(2026, 12, 5), status="PENDING_APPROVAL", run=1),
        rec("M", at(2027, 1, 10), status="PENDING_APPROVAL", run=2))
    assert population(factory, Q2_START, Q2_END) == {"M@2027-01-10"}


def test_a_month_end_position_is_unchanged(factory):
    """No lower bound: the newest row before the end, which already includes every carried-forward one."""
    add(factory, rec("N", at(2027, 1, 10), status="SAP_EXECUTION_PENDING"), rec("N", at(2027, 4, 1), run=2))
    assert population(factory, None, Q2_START) == {"N@2027-01-10"}
