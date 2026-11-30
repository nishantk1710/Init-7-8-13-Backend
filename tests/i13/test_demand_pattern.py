"""The OAR quantity suggestion by demand pattern -- app/initiatives/i13/demand_pattern.py.

The histories are real non-prod ones (plant 1300, Apr 2024 - Mar 2026), and
every expected number matches the request screen's own engine
(Init-7-8-13-Frontend/src/lib/assistant/request/demand-pattern.test.ts), so
what the requester locks is what submit checks.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.initiatives.i13 import demand_pattern as dp
from app.initiatives.i13.snapshot import MonthlyConsumption

LAST = "2026-03"

#: 5000021964 SEAL WINDOW LOADER -- Intermittent (7 issue months, steady sizes).
SEAL = [5, 0, 0, 0, 0, 0, 0, 5, 0, 0, 3, 1, 0, 0, 0, 5, 0, 0, 3, 0, 0, 1, 0, 0]
#: 5000021468 ROLLER PAINT 225 MM -- Lumpy (11 issue months, one of 37).
ROLLER = [10, 14, 10, 37, 6, 12, 0, 0, 0, 0, 0, 0, 0, 0, 5, 7, 20, 6, 10, 0, 0, 0, 0, 0]
#: 5000014848 BAG FIRST AID POUCHES KIT -- 3 issue months: not enough history.
FIRST_AID = [0, 0, 0, 0, 0, 0, 30, 0, 0, 0, 0, 0, 10, 0, 0, 0, 0, 0, 10, 0, 0, 0, 0, 0]
#: 5000036928 ELEMENT FILTER -- Smooth (every month, steady).
FILTER = [15, 4, 17, 5, 1, 7, 13, 12, 17, 12, 8, 9, 10, 12, 11, 14, 7, 13, 5, 9, 10, 9, 7, 5]


def series(values: list[int]) -> list[dp.MonthIssue]:
    """24 months ending 2026-03."""
    months = [dp._month_name(2024 * 12 + 3 + i) for i in range(len(values))]
    return dp.history_window(zip(months, values), LAST, 24)


def suggest(values, start=None, end=None, stock=0, level=0.9):
    return dp.suggest(
        series(values), stock_on_hand=Decimal(stock), open_po_quantity=Decimal("0"),
        window_start=start, window_end=end, level=level,
    )


THREE = (date(2026, 11, 27), date(2027, 2, 27))
SIX = (date(2026, 11, 27), date(2027, 5, 27))


class TestHistory:
    def test_fills_missing_months_with_zero_up_to_the_last_month(self) -> None:
        out = dp.history_window([("2026-02", Decimal("4"))], "2026-03", 3)
        assert [(m.month, m.quantity) for m in out] == [("2026-01", 0.0), ("2026-02", 4.0), ("2026-03", 0.0)]

    def test_the_last_full_month_is_the_one_before_the_reference_date(self) -> None:
        assert dp.last_full_month(date(2026, 11, 27)) == "2026-10"
        assert dp.last_full_month(date(2026, 1, 3)) == "2025-12"

    @pytest.mark.parametrize("store", ["sql", "memory"])
    def test_reads_the_serving_snapshot_either_way(self, store) -> None:
        months = (MonthlyConsumption(month="2026-03", issued_quantity=Decimal("5"), issue_count=1, received_quantity=Decimal("0")),)
        if store == "sql":
            snapshot = SimpleNamespace(
                reference_date=date(2026, 11, 27),
                usage_for=lambda material, plant: ((material, plant), months, Decimal("0"), "OAR"),
            )
        else:
            snapshot = SimpleNamespace(reference_date=date(2026, 11, 27), monthly_consumption={("M1", "1300"): months})
        history = dp.history_from_snapshot(snapshot, "M1", "1300", last_month="2026-03", months=24)
        assert history.last_month == "2026-03"
        assert len(history.series) == 24 and history.series[-1].quantity == 5.0
        # Unset: the month before the reference date (non-prod's would be empty months).
        assert dp.history_from_snapshot(snapshot, "M1", "1300", last_month=None, months=24).last_month == "2026-10"


class TestClassify:
    def test_uses_i07s_cutoffs(self) -> None:
        assert dp.classify([float(v) for v in FILTER]).pattern == dp.SMOOTH
        assert dp.classify([float(v) for v in SEAL]).pattern == dp.INTERMITTENT
        assert dp.classify([float(v) for v in ROLLER]).pattern == dp.LUMPY
        assert dp.classify([float(v) for v in FIRST_AID]).pattern == dp.UNCLASSIFIED

    def test_needs_five_issue_months(self) -> None:
        assert dp.classify([1.0, 0, 1, 0, 1, 0, 1, 0, 0, 0, 0, 0]).pattern == dp.UNCLASSIFIED
        assert dp.classify([1.0, 0, 1, 0, 1, 0, 1, 0, 1, 0, 0, 0]).pattern == dp.INTERMITTENT


class TestMonthTable:
    def test_plans_for_the_smallest_count_reaching_the_level(self) -> None:
        table = dp.month_table(0.5, 3)
        assert [round(r.cumulative, 3) for r in table] == [0.125, 0.5, 0.875, 1.0]
        assert dp.plan_months(table, 0.9) == 3
        assert dp.plan_months(table, 0.8) == 2

    def test_window_rounds_up_to_whole_months_between_1_and_12(self) -> None:
        start = date(2026, 11, 27)
        assert dp.window_months(start, date(2027, 2, 27)) == 3
        assert dp.window_months(start, date(2027, 2, 28)) == 4
        assert dp.window_months(start, date(2026, 11, 30)) == 1
        assert dp.window_months(start, date(2029, 1, 1)) == 12
        assert dp.window_months(start, date(2026, 11, 1)) is None
        assert dp.window_months(None, date(2027, 1, 1)) is None


class TestSuggest:
    def test_smooth_keeps_todays_rule(self) -> None:
        result = suggest(FILTER, stock=4)
        assert (result.method, result.suggested, result.reason_required) == (dp.AVERAGE, 108, True)

    def test_intermittent_waits_for_the_window(self) -> None:
        result = suggest(SEAL)
        assert result.needs_window and result.suggested is None

    def test_intermittent_is_sized_by_issue_months_and_held_to_the_ceiling(self) -> None:
        three = suggest(SEAL, *THREE)
        assert (three.plan_months, three.suggested, three.capped) == (2, 7, False)
        six = suggest(SEAL, *SIX)
        # 3 x 3.29 = 9.9 -> 10, above 0.75 x 12 = 9.
        assert (six.plan_months, six.suggested, six.capped, six.ceiling) == (3, 9, True, 9)
        assert six.counts_saving and six.reason_required

    def test_stock_is_taken_off_and_rounded_down(self) -> None:
        assert suggest(SEAL, *THREE, stock="2.5").suggested == 4  # 7 - 2.5 = 4.5 -> 4

    def test_lumpy_is_a_guide_without_reason_or_saving(self) -> None:
        result = suggest(ROLLER, *SIX)
        assert (result.suggested, result.largest_month, result.advisory) == (40, 37, True)
        assert not result.counts_saving and not result.reason_required

    def test_no_pattern_suggests_nothing_and_asks_nothing(self) -> None:
        result = suggest(FIRST_AID, *SIX)
        assert (result.method, result.suggested, result.reason_required) == (dp.NONE, None, False)

    def test_reason_states_the_24_months_and_the_chance(self) -> None:
        """The same sentences as the screen (demand-pattern.test.ts)."""
        assert suggest(FILTER, stock=4).reason == 'Last 24 months (Apr 2024 – Mar 2026): used steadily. The last 12 months averaged 9.33 a month × 12 = 112. Minus 4 in stock or on order = 108.'
        assert suggest(SEAL, *THREE).reason == 'Last 24 months (Apr 2024 – Mar 2026): used in 7 of 24 months (a 29% chance in any month), about 3.3 each time. For your 3-month window, planning for 2 months of use has a 97% chance of being enough (90% needed): 2 × 3.3 ≈ 7. Minus 0 in stock or on order = 7.'
        assert suggest(SEAL, *SIX).reason == "Last 24 months (Apr 2024 – Mar 2026): used in 7 of 24 months (a 29% chance in any month), about 3.3 each time. For your 6-month window, planning for 3 months of use has a 93% chance of being enough (90% needed): 3 × 3.3 ≈ 10, held to one year's use (9). Minus 0 in stock or on order = 9."
        assert suggest(ROLLER, *SIX).reason == 'Last 24 months (Apr 2024 – Mar 2026): used in 11 of 24 months (a 46% chance in any month), usually 10 at a time but up to 37 in a month, so amounts are hard to predict. Rough guide for your 6-month window: 4 months of use (92% chance of being enough) × 10 = 40. Minus 0 in stock or on order = 40.'
        assert suggest(FIRST_AID, *SIX).reason == 'Last 24 months (Apr 2024 – Mar 2026): used in only 3 months. At least 5 are needed to see a pattern, so no quantity is suggested.'

    def test_a_lower_level_plans_for_fewer_months(self) -> None:
        # 6 months, p = 29%: 2 issue months cover 76%. At 75% that is enough:
        # 2 x 3.29 = 6.6 -> 7. At 80% it is not, and 3 are planned (-> 9).
        assert suggest(SEAL, *SIX, level=0.75).suggested == 7
        assert suggest(SEAL, *SIX, level=0.8).suggested == 9
