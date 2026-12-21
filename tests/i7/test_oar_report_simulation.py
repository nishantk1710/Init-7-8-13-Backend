"""The stock simulation, checked by hand. Each expected figure was worked out period by period on paper."""

import pytest

from app.initiatives.i7.oar_report.simulation import simulate


def test_no_stockout_by_hand():
    """demand 3,0,4,2,0,5; ROP 4, max 10, lead 2 periods; start 10 on hand.
    t0 serve 3 -> 7.  t1 serve 0 -> 7.  t2 serve 4 -> 3, position 3 <= 4: order 7, due end of t4.
    t3 serve 2 -> 1 (position 1 + 7 = 8, no order).  t4 serve 0, receive 7 -> 8.
    t5 serve 5 -> 3, position 3 <= 4: order 7, due t7 (after the run).
    stock at the end of each period: 7,7,3,1,8,3 -> sum 29, mean 29/6.  Nothing unserved.
    One order is received inside the run, and its lead time was covered; the other is not measured."""
    r = simulate([3, 0, 4, 2, 0, 5], rop=4, max_stock=10, lead_periods=2)
    assert (r.demand_total, r.served_total, r.fill_rate) == (14, 14, 1.0)
    assert (r.stockout_events, r.stockout_periods) == (0, 0)
    assert r.stock_sum == 29 and r.average_stock == pytest.approx(29 / 6)
    assert (r.orders_placed, r.cycles_measured, r.cycles_covered, r.cycle_coverage) == (2, 1, 1, 1.0)


def test_a_stockout_by_hand():
    """demand 6,6,0,0; ROP 2, max 6, lead 2; start 6.
    t0 serve 6 -> 0, position 0 <= 2: order 6, due end of t2.
    t1 demand 6, nothing on hand: 6 lost (event 1). The order was open (placed 0 < 1 <= 2): its lead time is NOT covered.
    t2 receive 6 -> 6.  t3 -> 6.   stock: 0,0,6,6 -> sum 12, mean 3.
    served 6 of 12 -> fill rate 0.5; one cycle measured, none covered."""
    r = simulate([6, 6, 0, 0], rop=2, max_stock=6, lead_periods=2)
    assert (r.demand_total, r.served_total, r.fill_rate) == (12, 6, 0.5)
    assert (r.stockout_events, r.stockout_periods) == (1, 1)
    assert (r.stock_sum, r.average_stock) == (12, 3.0)
    assert (r.orders_placed, r.cycles_measured, r.cycles_covered, r.cycle_coverage) == (1, 1, 0, 0.0)
    assert r.shortfall_total == 6


def test_consecutive_short_periods_are_one_event():
    """Nothing on hand, demand 1 every period for 3 periods, ROP 0, max 1, lead 5 (the order cannot arrive in time):
    t0 serve 1 -> 0, position 0 <= 0: order 1 (due t5). t1, t2: unserved -> ONE event over two periods."""
    r = simulate([1, 1, 1], rop=0, max_stock=1, lead_periods=5)
    assert (r.stockout_events, r.stockout_periods, r.served_total) == (1, 2, 1)


def test_two_separate_runs_are_two_events():
    """start 1: t0 serve 1; t1 unserved; t2 none wanted; t3 unserved -> two events (the gap period ends the first)."""
    r = simulate([1, 1, 0, 1], rop=0, max_stock=1, lead_periods=9)
    assert (r.stockout_events, r.stockout_periods) == (2, 2)


def test_no_demand_has_no_fill_rate_but_holds_stock():
    r = simulate([0, 0, 0], rop=1, max_stock=4, lead_periods=1)
    assert r.fill_rate is None and r.average_stock == 4 and r.orders_placed == 0 and r.cycle_coverage is None


def test_an_order_is_for_max_minus_the_position():
    """ROP 3, max 10, lead 1. t0 demand 8 -> 2 on hand, position 2 <= 3: order 8, received at the end of t1.
    t1 demand 1 -> 1, then +8 -> 9, position 9 > 3 (no new order)."""
    r = simulate([8, 1], rop=3, max_stock=10, lead_periods=1)
    assert r.orders_placed == 1 and r.stock_sum == 2 + 9


def test_rejects_a_bad_rule():
    with pytest.raises(ValueError):
        simulate([1], rop=5, max_stock=4, lead_periods=1)
    with pytest.raises(ValueError):
        simulate([1], rop=1, max_stock=4, lead_periods=0)
