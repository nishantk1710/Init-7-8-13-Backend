"""A stock simulation under a reorder point (ROP) and a max stock.

PURE: no database, no clock, no randomness. Used by the backtest to ask "had this ROP and max been in force over the
last 12 months, what would have happened?", with the material's ACTUAL issues and its lead time.

The replenishment rule is SAP Min-Max (``MARC.DISMM = VB``): stock is reviewed at the end of every period, and when the
inventory position (on hand + on order) is at or below the ROP an order is raised for ``max - position``. Per period::

    1. demand is served from stock on hand; what stock cannot serve is LOST (not backordered)
    2. orders due this period are received
    3. review: position <= ROP  ->  order max - position, arriving ``lead_periods`` periods later

so an order placed at the end of period ``t`` is received at the end of period ``t + L``, and the demand of periods
``t + 1 .. t + L`` -- exactly the lead-time demand the ROP is sized against -- is served without it.

Assumptions, all stated in the report: the simulation starts with ``max`` on hand and nothing on order; demand that cannot
be served is lost; there is one supplier lead time per material (the one the sizing used); a lead time is a whole number
of periods (rounded UP).

Metrics:

* **stockout event** -- a run of consecutive periods in which some demand went unserved counts once;
* **fill rate** -- units served / units demanded (``None`` with no demand);
* **average stock** -- the mean of on hand at the end of each period, in units;
* **cycle coverage** -- of the orders whose whole lead time fell inside the simulation, the share in which no demand
  went unserved during it. This is the quantity a ROP sized for a service level promises ("the lead-time demand is covered
  with probability p"), so it is what the target is compared against.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class SimulationResult:
    periods: int
    demand_total: float
    served_total: float
    stockout_events: int
    stockout_periods: int
    stock_sum: float
    """Sum over periods of the stock on hand at the end of the period (``average_stock`` x ``periods``)."""
    orders_placed: int
    cycles_measured: int
    cycles_covered: int

    @property
    def shortfall_total(self) -> float:
        return self.demand_total - self.served_total

    @property
    def fill_rate(self) -> float | None:
        return self.served_total / self.demand_total if self.demand_total > 0 else None

    @property
    def average_stock(self) -> float:
        return self.stock_sum / self.periods if self.periods else 0.0

    @property
    def cycle_coverage(self) -> float | None:
        return self.cycles_covered / self.cycles_measured if self.cycles_measured else None


def simulate(
    demand: Sequence[float],
    rop: int,
    max_stock: int,
    lead_periods: int,
    *,
    start_stock: float | None = None,
) -> SimulationResult:
    """Run the rule over ``demand`` (one number per period, oldest first)."""
    if lead_periods < 1:
        raise ValueError("lead_periods must be at least 1")
    if max_stock < rop:
        raise ValueError("max_stock must be at least the ROP")
    on_hand = float(max_stock if start_stock is None else start_stock)
    # An open order: [arrival period, quantity, placed period, demand went unserved during its lead time]
    open_orders: list[list] = []
    demand_total = served_total = stock_sum = 0.0
    events = stockout_periods = orders = measured = covered = 0
    in_stockout = False

    for t, wanted in enumerate(demand):
        wanted = float(wanted)
        served = min(on_hand, wanted)
        short = wanted - served
        on_hand -= served
        demand_total += wanted
        served_total += served
        if short > 1e-9:
            stockout_periods += 1
            if not in_stockout:
                events += 1
            in_stockout = True
            for order in open_orders:
                if order[2] < t <= order[0]:
                    order[3] = True
        else:
            in_stockout = False

        for order in [o for o in open_orders if o[0] == t]:
            on_hand += order[1]
            open_orders.remove(order)
            measured += 1
            covered += 0 if order[3] else 1

        position = on_hand + sum(o[1] for o in open_orders)
        if position <= rop:
            quantity = max_stock - position
            if quantity > 0:
                open_orders.append([t + lead_periods, quantity, t, False])
                orders += 1
        stock_sum += on_hand

    return SimulationResult(
        periods=len(demand),
        demand_total=demand_total,
        served_total=served_total,
        stockout_events=events,
        stockout_periods=stockout_periods,
        stock_sum=stock_sum,
        orders_placed=orders,
        cycles_measured=measured,
        cycles_covered=covered,
    )
