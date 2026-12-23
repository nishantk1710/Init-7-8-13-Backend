"""The "Consumption (12M)" figures one list row carries. Shared by the Stock item / OAR list and the Stock item to OAR
list, so the three tables read one shape."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from app.initiatives.i7.consumption_summary import WindowConsumption


class ConsumptionWindowInfo(BaseModel):
    """How much and how often a material-plant was used in the latest 12 months (see
    ``i7.consumption_summary`` for the rules)."""

    model_config = ConfigDict(frozen=True)

    window_start: str
    """``YYYY-MM``: first month of the window."""
    window_end: str
    """``YYYY-MM``: last month of the window (the latest complete month the figures run to)."""
    months: int
    quantity: Decimal
    """Net issued quantity over the window, in the base unit; each month floored at zero."""
    issue_count: int
    """Issue transactions minus reversals over the window, floored at zero."""
    months_with_use: int
    """Months of the window with net quantity above zero."""
    last_used: str | None
    """``YYYY-MM`` of the latest month with use up to the window's end, from all staged history; null when never."""
    unit_of_measure: str | None
    """SAP base unit as staged; null when the extract gave none."""

    @classmethod
    def from_window(cls, window: WindowConsumption) -> "ConsumptionWindowInfo":
        return cls(
            window_start=f"{window.window_start:%Y-%m}",
            window_end=f"{window.window_end:%Y-%m}",
            months=window.months,
            quantity=window.quantity,
            issue_count=window.issue_count,
            months_with_use=window.months_with_use,
            last_used=f"{window.last_used:%Y-%m}" if window.last_used else None,
            unit_of_measure=window.unit_of_measure,
        )

