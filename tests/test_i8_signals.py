"""The register's signals, and -- as much -- what must never raise one.

Each "not a signal" case below is a rule a first cut of this did raise, and
the 19-Nov-2026 production analysis showed was wrong. They are tests because
the reasoning is not obvious from the code: nothing in the data says "this is
the rotable cycle working properly".
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.initiatives.i8 import signals
from app.initiatives.i8.register import (
    NEW_PURCHASE,
    ORDERED_OPEN,
    ORDERED_RECEIVED,
    PR_RAISED,
    REPAIR,
    RFQ_RAISED,
)
from app.initiatives.i8.service import MaterialHistoryEntry

TODAY = date(2026, 11, 24)


def entry(**over) -> MaterialHistoryEntry:
    values = dict(
        material_id="8000000944",
        raised_at=date(2026, 1, 10),
        line_type=REPAIR,
        status=ORDERED_OPEN,
        due_date=date(2026, 2, 10),
        plant="1300",
        purchase_requisition="2000028722",
        requisition_item="00010",
        purchase_order="4500001706",
        order_item="00010",
        value=None,
    )
    values.update(over)
    return MaterialHistoryEntry(**values)


def codes(history) -> list[str]:
    return [s.code for s in signals.signals_for(history, today=TODAY)]


class TestTheRepairThatHasNotComeBack:
    def test_a_purchase_raised_while_a_late_repair_is_out(self) -> None:
        history = [
            entry(line_type=NEW_PURCHASE, status=PR_RAISED, raised_at=date(2026, 11, 12),
                  purchase_order=None, order_item=None, purchase_requisition="1000326982"),
            entry(),  # the repair, promised Feb, still open
        ]
        assert signals.REPAIR_STILL_OUT in codes(history)

    def test_it_says_how_late_the_repair_is(self) -> None:
        history = [
            entry(line_type=NEW_PURCHASE, status=PR_RAISED, raised_at=date(2026, 11, 12),
                  purchase_order=None, purchase_requisition="1000326982"),
            entry(),
        ]
        found = next(s for s in signals.signals_for(history, today=TODAY) if s.code == signals.REPAIR_STILL_OUT)
        assert "287 days past its promised date" in found.detail
        assert any("4500001706" in line for line in found.evidence)

    def test_a_repair_running_to_time_raises_nothing(self) -> None:
        """The system working. This is the case that would have made the flag
        fire on nearly every purchase and taught people to ignore it."""
        history = [
            entry(line_type=NEW_PURCHASE, status=PR_RAISED, raised_at=date(2026, 11, 12),
                  purchase_order=None, purchase_requisition="1000326982"),
            entry(due_date=date(2026, 12, 20)),
        ]
        assert signals.REPAIR_STILL_OUT not in codes(history)

    def test_a_repair_with_no_promised_date_raises_nothing(self) -> None:
        """19 of 44 open repairs on prod had no promised date. "Late" cannot be
        asserted about them, so it is not."""
        history = [
            entry(line_type=NEW_PURCHASE, status=PR_RAISED, raised_at=date(2026, 11, 12),
                  purchase_order=None, purchase_requisition="1000326982"),
            entry(due_date=None),
        ]
        assert signals.REPAIR_STILL_OUT not in codes(history)

    def test_a_repair_raised_after_the_purchase_replaces_nothing(self) -> None:
        history = [
            entry(raised_at=date(2026, 11, 20), due_date=date(2026, 11, 21)),
            entry(line_type=NEW_PURCHASE, status=PR_RAISED, raised_at=date(2026, 1, 5),
                  purchase_order=None, purchase_requisition="1000326982"),
        ]
        assert signals.REPAIR_STILL_OUT not in codes(history)

    def test_a_repair_already_received_raises_nothing(self) -> None:
        history = [
            entry(line_type=NEW_PURCHASE, status=PR_RAISED, raised_at=date(2026, 11, 12),
                  purchase_order=None, purchase_requisition="1000326982"),
            entry(status=ORDERED_RECEIVED),
        ]
        assert signals.REPAIR_STILL_OUT not in codes(history)

    def test_nothing_is_raised_without_a_purchase_to_raise_it_against(self) -> None:
        assert signals.REPAIR_STILL_OUT not in codes([entry()])


class TestRequestsNobodyHasOrdered:
    def test_two_waiting_requests_are_a_backlog(self) -> None:
        history = [
            entry(status=PR_RAISED, purchase_order=None, raised_at=date(2026, 6, 30)),
            entry(status=PR_RAISED, purchase_order=None, raised_at=date(2026, 7, 2)),
        ]
        assert signals.UNORDERED_BACKLOG in codes(history)

    def test_it_says_how_long_the_oldest_has_waited(self) -> None:
        history = [
            entry(status=PR_RAISED, purchase_order=None, raised_at=date(2026, 6, 30)),
            entry(status=RFQ_RAISED, purchase_order=None, raised_at=date(2026, 7, 2)),
        ]
        found = next(s for s in signals.signals_for(history, today=TODAY) if s.code == signals.UNORDERED_BACKLOG)
        assert "147 days" in found.detail
        assert found.headline.startswith("2 requests")

    def test_one_waiting_request_is_a_queue_not_a_backlog(self) -> None:
        history = [entry(status=PR_RAISED, purchase_order=None)]
        assert signals.UNORDERED_BACKLOG not in codes(history)

    def test_an_rfq_is_still_waiting(self) -> None:
        """Asking vendors for a price is not an order."""
        history = [
            entry(status=RFQ_RAISED, purchase_order=None),
            entry(status=RFQ_RAISED, purchase_order=None, raised_at=date(2026, 3, 1)),
        ]
        assert signals.UNORDERED_BACKLOG in codes(history)


class TestWhatMustNeverRaiseASignal:
    """Each of these was wrong on the 19-Nov-2026 production analysis."""

    def test_several_repairs_open_at_once_is_not_a_signal(self) -> None:
        """Normal where a site runs identical units: 21 parts, 77 lines. It
        matters only when the requests never move, which is the backlog rule."""
        history = [entry(), entry(purchase_order="4500001733"), entry(purchase_order="4500001674")]
        assert codes(history) == []

    def test_a_part_repaired_and_bought_over_the_years_is_not_a_signal(self) -> None:
        """The ordinary life of a rotable. Everything here is finished."""
        history = [
            entry(status=ORDERED_RECEIVED),
            entry(line_type=NEW_PURCHASE, status=ORDERED_RECEIVED, raised_at=date(2025, 3, 1)),
            entry(status=ORDERED_RECEIVED, raised_at=date(2024, 5, 1)),
        ]
        assert codes(history) == []

    def test_an_empty_history_raises_nothing(self) -> None:
        assert codes([]) == []


class TestARepairDearerThanAReplacement:
    """The WARMAN pump case: a repair ordered at R515,467.50 against a new
    price of R215,056. Worth asking about, and the register is the only place
    the two numbers sit side by side.
    """

    PRICE = Decimal("215056.00")

    def test_a_repair_above_the_new_price_is_raised(self) -> None:
        history = [entry(value=Decimal("515467.50"))]
        found = signals.signals_for(history, today=TODAY, new_price=self.PRICE)
        assert signals.REPAIR_ABOVE_NEW_PRICE in [s.code for s in found]

    def test_it_quotes_both_numbers_and_the_ratio(self) -> None:
        history = [entry(value=Decimal("515467.50"))]
        found = next(
            s
            for s in signals.signals_for(history, today=TODAY, new_price=self.PRICE)
            if s.code == signals.REPAIR_ABOVE_NEW_PRICE
        )
        assert "515,467.50" in found.detail
        assert "215,056.00" in found.detail
        assert "240%" in found.detail

    def test_a_repair_below_the_new_price_is_the_normal_case(self) -> None:
        history = [entry(value=Decimal("71362.20"))]
        assert signals.REPAIR_ABOVE_NEW_PRICE not in [
            s.code for s in signals.signals_for(history, today=TODAY, new_price=self.PRICE)
        ]

    def test_without_a_price_nothing_is_claimed(self) -> None:
        history = [entry(value=Decimal("515467.50"))]
        assert signals.signals_for(history, today=TODAY, new_price=None) == ()

    def test_the_r1_placeholder_can_never_raise_it(self) -> None:
        """MBEW carries R1.00 on parts nobody has priced. Compared against
        that, every repair ever ordered looks extravagant -- so the caller
        passes None for a placeholder and this asserts the floor as well."""
        history = [entry(value=Decimal("2515.82"))]
        assert signals.signals_for(history, today=TODAY, new_price=Decimal("0")) == ()

    def test_a_purchase_dearer_than_the_new_price_is_not_this_signal(self) -> None:
        """This rule is about repairing costing more than replacing. What a
        purchase cost is not that comparison."""
        history = [entry(line_type=NEW_PURCHASE, value=Decimal("999999.00"), status=ORDERED_RECEIVED)]
        assert signals.REPAIR_ABOVE_NEW_PRICE not in [
            s.code for s in signals.signals_for(history, today=TODAY, new_price=self.PRICE)
        ]
