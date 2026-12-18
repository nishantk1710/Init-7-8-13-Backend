"""The reservation behind a quantity suggestion (user review, Dec 2026, observation 10)."""

from decimal import Decimal as D

from app.initiatives.i13.reserve import held_of, reserve_quantity


def test_to_buy_four_against_five_in_stock_reserve_nine() -> None:
    assert reserve_quantity(D("4"), D("5"), D("25")) == 9


def test_nothing_to_buy_reserves_what_stock_covers_of_the_need() -> None:
    held = held_of(D("23000"), D("50150"))
    assert reserve_quantity(D("0"), held, D("30000")) == 30000  # issue only
    assert reserve_quantity(D("0"), held, D("100000")) == 73150  # the rest would be a PR


def test_part_units_round_so_the_buy_still_happens() -> None:
    assert reserve_quantity(D("4"), D("5.5"), D("25")) == 10  # PR for 4.5: at least the 4
    assert reserve_quantity(D("0"), D("5.5"), D("25")) == 5  # never more than stock holds
    assert reserve_quantity(D("0"), D("0.4"), D("3")) == 0  # nothing to reserve


def test_unknown_holdings_count_as_none() -> None:
    assert held_of(None, None) == 0
    assert reserve_quantity(D("8"), held_of(None, D("0")), D("8")) == 8
