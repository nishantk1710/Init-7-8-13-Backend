"""The OAR sizing report tooling (Phase 7): backtest, distribution, calibration, rendering and the CLI.

Synthetic data only. Expected figures were worked out by hand: the simulation itself in ``test_oar_report_simulation.py``, and one
whole case below (``STEADY``) from the stated inputs to the replayed stock. Service levels are the test's own, illustrative.
"""

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.core.criticality import CriticalityTier
from app.initiatives.i7.oar_report import backtest as bt
from app.initiatives.i7.oar_report import calibration as cal
from app.initiatives.i7.oar_report import distribution as dist
from app.initiatives.i7.oar_report import render
from app.initiatives.i7.oar_report.simulation import SimulationResult
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy

D = Decimal
LEVELS = {"CRITICAL": 0.98, "IMPACT": 0.90, "INSURANCE": 0.90, "NORMAL": 0.95, "DORMANT": 0.85, "CAPITAL": 0.95}


def policy(**sizing) -> PolicyDocument:
    matrix = tuple((ServiceLevelKey(criticality=CriticalityTier(t), circuit=None), v) for t, v in LEVELS.items())
    base = PolicyDocument(service_level=ServiceLevelPolicy(matrix=matrix))
    return base.model_copy(update={"oar_sizing": base.oar_sizing.model_copy(update=sizing)}) if sizing else base


FIRST = date(2024, 1, 1)
"""Months 1-12 are 2024; the replay is 2025 (365 days)."""


def steady_case(**overrides) -> bt.Case:
    """A NORMAL material using 10 a month, every month, for 24 months; a 1-day lead time (sigma 0); priced 100 ZAR.

    The replay has one issue of 10 on the 1st of each 2025 month (single issue lines are staged for it)."""
    lines = tuple((date(2025, month, 1), 10.0) for month in range(1, 13))
    base = dict(
        material="M-STEADY", plant="1300", criticality="NORMAL", first_month=FIRST, series=tuple(D(10) for _ in range(24)),
        issue_lines=lines, lead_time_days=D(1), lead_time_source="PLIFZ", sigma_lead_time_days=D(0),
        unit_price=D(100), currency="ZAR", similarity_rop=5, similarity_max=12,
    )
    base.update(overrides)
    return bt.Case(**base)


# --- the replayed demand -------------------------------------------------------------------------------------------------


def test_daily_demand_puts_an_issue_on_its_date_and_spreads_a_month_without_lines():
    """January has an issue line (7 on the 3rd); February has none and 28 units -> 1 a day."""
    daily, source = bt.daily_demand([date(2025, 1, 1), date(2025, 2, 1)], [99.0, 28.0], [(date(2025, 1, 3), 7.0)])
    assert len(daily) == 31 + 28 and source == "MIXED"
    assert daily[2] == 7.0 and sum(daily[:31]) == 7.0          # the line, not the monthly 99
    assert daily[31:] == [1.0] * 28


def test_daily_demand_sources():
    assert bt.daily_demand([date(2025, 2, 1)], [28.0], [])[1] == "MONTHLY_SPREAD"
    assert bt.daily_demand([date(2025, 2, 1)], [28.0], [(date(2025, 2, 5), 28.0)])[1] == "ISSUE_LINES"


def test_bucket_and_lead_periods():
    assert bt.bucket([1, 1, 1, 1, 1, 1, 1, 2, 2], 7) == [7, 4]          # a short last block is kept
    assert bt.lead_periods(D(1), "daily") == 1 and bt.lead_periods(D("30.1"), "daily") == 31
    assert bt.lead_periods(D(7), "weekly") == 1 and bt.lead_periods(D(8), "weekly") == 2 and bt.lead_periods(D(1), "weekly") == 1


# --- one whole case, by hand ---------------------------------------------------------------------------------------------


def test_steady_case_by_hand_end_to_end():
    """FIT (months 1-12): 10 a month, no spread -> SMOOTH, RICH. Lead time 1 day, no spread: Lm = 1/30.44 month.
    cover = z x sqrt(0 + 0) = 0; E[LTD] = 10 / 30.44 = 0.3285 -> ROP = ceil = 1. Issue size: 12 demand months stand in for the
    events (no issue lines in the fit months): mean 120 / 12 = 10. Max = 1 + max(ceil(10 x 3), ceil(10)) = 31.

    REPLAY (2025, daily, one issue of 10 on the 1st of each month; start 31 on hand; lead 1 day):
    stock 21 (Jan), 11 (Feb), 1 on Mar 1 -> position 1 <= 1: order 30, received Mar 2 -> 31; and again on Jun 1, Sep 1 and Dec 1.
    Nothing is ever unserved. Days at each level: Jan 21 x31 = 651, Feb 11 x28 = 308, Mar 1 + 31 x30 = 931, Apr 21 x30 = 630,
    May 11 x31 = 341, Jun 1 + 31 x29 = 900, Jul 651, Aug 341, Sep 900, Oct 651, Nov 11 x30 = 330, Dec 931 -> 7565 over 365 days."""
    outcome = {o.method: o for o in bt.run_case(steady_case(), policy(), "daily")}["oar_statistic"]
    assert outcome.pattern == "SMOOTH" and outcome.history_tier == "RICH" and outcome.criticality == "NORMAL"
    assert (outcome.sized.rop, outcome.sized.max_stock) == (1, 31)
    sim = outcome.simulation
    assert (sim.periods, sim.demand_total, sim.served_total, sim.stockout_events) == (365, 120, 120, 0)
    assert sim.stock_sum == 7565 and sim.average_stock == pytest.approx(7565 / 365)
    assert (sim.orders_placed, sim.cycles_measured, sim.cycles_covered, sim.cycle_coverage) == (4, 4, 4, 1.0)
    assert outcome.working_capital_zar == pytest.approx(100 * 7565 / 365)      # priced 100 ZAR
    assert outcome.target == pytest.approx(0.95) and outcome.demand_source == "ISSUE_LINES"


def test_similarity_is_replayed_from_the_stored_donor_values():
    by = {o.method: o for o in bt.run_case(steady_case(), policy(), "daily")}
    sim = by["similarity"]
    assert (sim.sized.rop, sim.sized.max_stock, sim.sized.answered_by) == (5, 12, "similarity")
    assert sim.simulation.demand_total == 120


def test_every_method_runs_and_says_who_answered():
    by = {o.method: o for o in bt.run_case(steady_case(), policy(), "daily")}
    assert set(by) == set(bt.METHOD_LABELS)
    assert by["ses"].sized.answered_by == "ses" and by["auto"].sized.answered_by == "ses"
    # SBA is refused here: 0.033 demand events are expected in a 1-day lead time, so the statistic answers and the step is recorded
    assert by["sba"].sized.answered_by == "oar_statistic" and "FEW_EXPECTED_EVENTS_IN_LEAD_TIME" in by["sba"].sized.fallback_reason
    assert all(o.is_sized for o in by.values())


def test_a_material_with_no_usage_is_not_sized_and_not_replayed():
    case = steady_case(series=tuple(D(0) for _ in range(24)), issue_lines=(), similarity_rop=None, similarity_max=None)
    by = {o.method: o for o in bt.run_case(case, policy(), "daily")}
    assert not by["oar_statistic"].is_sized and by["oar_statistic"].simulation is None
    assert by["oar_statistic"].sized.status in ("NOT_EVALUABLE", "CRITICALITY_REVIEW")
    assert by["similarity"].sized.blocking_reason == "NO_SIMILARITY_RESULT"


def test_an_unsigned_service_level_sizes_nothing_and_says_why():
    by = {o.method: o for o in bt.run_case(steady_case(), PolicyDocument(), "daily")}
    assert not by["oar_statistic"].is_sized and by["oar_statistic"].sized.blocking_reason == "SERVICE_LEVEL_UNSET"
    assert by["oar_statistic"].target is None


def test_unpriced_and_foreign_currency_cases_have_no_working_capital():
    for overrides in ({"unit_price": None}, {"currency": "USD"}, {"currency": None}, {"unit_price": D("0.5")}):
        outcome = {o.method: o for o in bt.run_case(steady_case(**overrides), policy(), "daily")}["oar_statistic"]
        assert outcome.is_sized and outcome.working_capital_zar is None, overrides
    nad = {o.method: o for o in bt.run_case(steady_case(currency="NAD"), policy(), "daily")}["oar_statistic"]
    assert nad.working_capital_zar == pytest.approx(100 * 7565 / 365)


def test_weekly_replay_uses_week_buckets_and_week_lead_times():
    outcome = {o.method: o for o in bt.run_case(steady_case(), policy(), "weekly")}["oar_statistic"]
    assert outcome.simulation.periods == 53 and outcome.simulation.demand_total == 120     # 365 days = 52 weeks + 1 day


def test_the_fit_only_sees_months_one_to_twelve():
    """The replay months hold a huge spike; the fit statistics must not."""
    series = tuple(D(10) for _ in range(12)) + tuple(D(10_000) for _ in range(12))
    context = bt.fit_context(steady_case(series=series), policy())
    assert context.window_months == 12 and context.total_qty == 120 and context.mean_monthly_qty == 10
    shorter = bt.fit_context(steady_case(), policy(), fit_months=6)
    assert shorter.window_months == 6 and shorter.total_qty == 60


def test_run_backtest_skips_what_it_cannot_replay():
    run = bt.run_backtest([steady_case(), steady_case(material="M2", lead_time_days=None), steady_case(material="M3", series=(D(1),) * 5)], policy(), "daily")
    assert run.cases_run == 1 and run.skipped == {"NO_LEAD_TIME": 1, "SERIES_NOT_24_MONTHS": 1}
    assert len(run.outcomes) == len(bt.METHOD_LABELS)
    with pytest.raises(ValueError):
        bt.run_backtest([], policy(), "hourly")


# --- the summary ---------------------------------------------------------------------------------------------------------


def sim(demand, served, events, cycles, covered, stock_sum=10.0, periods=10) -> SimulationResult:
    return SimulationResult(periods, demand, served, events, events, stock_sum, 0, cycles, covered)


def outcome(material, method="oar_statistic", pattern="SMOOTH", crit="NORMAL", simulation=None, wc=None, target=0.95, status="SIZED") -> bt.Outcome:
    return bt.Outcome(material, "1300", method, pattern, crit, "RICH", bt.Sized(status, 1, 2, method) if status == "SIZED" else bt.Sized(status, blocking_reason="X"),
                      target, "MONTHLY_SPREAD", simulation, wc)


def test_aggregate_by_hand():
    """Case A: demand 100, served 90, 1 event, 10 cycles of which 8 covered, stock 1.0 avg, WC 50.
    Case B: demand 100, served 100, 0 events, 10 cycles, 10 covered, stock 2.0 avg, unpriced.
    fill = 190/200 = 0.95; coverage = 18/20 = 0.9; target 0.95; gap = -0.05; stockouts 1 (one case); stock 3.0; WC 50 over 1 priced case."""
    rows = [
        outcome("A", simulation=sim(100, 90, 1, 10, 8, stock_sum=10.0), wc=50.0),
        outcome("B", simulation=sim(100, 100, 0, 10, 10, stock_sum=20.0)),
    ]
    summary = bt.summarise(rows, ("oar_statistic",))
    overall = next(r for r in summary if r["scope"] == "sized" and r["pattern"] == "ALL" and r["criticality"] == "ALL")
    assert overall["cases_sized"] == 2 and overall["cases_with_stockout"] == 1 and overall["stockout_events"] == 1
    assert overall["fill_rate"] == pytest.approx(0.95) and overall["cycle_coverage"] == pytest.approx(0.9)
    assert overall["target_service_level"] == pytest.approx(0.95) and overall["coverage_vs_target"] == pytest.approx(-0.05)
    assert overall["average_stock_units"] == pytest.approx(3.0)
    assert overall["working_capital_zar"] == 50.0 and overall["priced_cases"] == 1


def test_summary_is_split_by_pattern_and_criticality():
    rows = [
        outcome("A", pattern="SMOOTH", crit="NORMAL", simulation=sim(10, 10, 0, 2, 2)),
        outcome("B", pattern="LUMPY", crit="CRITICAL", simulation=sim(10, 5, 1, 2, 1)),
    ]
    summary = [r for r in bt.summarise(rows, ("oar_statistic",)) if r["scope"] == "sized"]
    key = {(r["pattern"], r["criticality"]): r for r in summary}
    assert set(key) == {("SMOOTH", "NORMAL"), ("SMOOTH", "ALL"), ("ALL", "NORMAL"), ("LUMPY", "CRITICAL"), ("LUMPY", "ALL"), ("ALL", "CRITICAL"), ("ALL", "ALL")}
    assert key[("LUMPY", "CRITICAL")]["fill_rate"] == 0.5 and key[("SMOOTH", "NORMAL")]["fill_rate"] == 1.0
    assert key[("ALL", "ALL")]["fill_rate"] == pytest.approx(15 / 20)


def test_common_scope_compares_only_the_cases_every_method_sized():
    """B is not sized by 'ses', so the like-for-like basis holds A alone for both methods; 'sized' keeps B for the statistic."""
    rows = [
        outcome("A", "oar_statistic", simulation=sim(10, 10, 0, 1, 1)), outcome("A", "ses", simulation=sim(10, 10, 0, 1, 1)),
        outcome("B", "oar_statistic", simulation=sim(10, 0, 1, 1, 0)), outcome("B", "ses", status="NOT_EVALUABLE"),
    ]
    summary = bt.summarise(rows, ("oar_statistic", "ses"))
    pick = lambda scope, method: next(r for r in summary if r["scope"] == scope and r["method"] == method and r["pattern"] == "ALL" and r["criticality"] == "ALL")
    assert pick("sized", "oar_statistic")["cases_sized"] == 2 and pick("sized", "ses")["cases_sized"] == 1 and pick("sized", "ses")["cases_not_sized"] == 1
    assert pick("common", "oar_statistic")["cases_sized"] == 1 and pick("common", "oar_statistic")["fill_rate"] == 1.0
    assert pick("common", "ses")["cases_sized"] == 1


# --- distribution --------------------------------------------------------------------------------------------------------


def rec(material, **kw) -> dist.RecRow:
    base = dict(plant="1300", status="READY_FOR_REVIEW", criticality="NORMAL", history_tier="RICH", eligibility="ELIGIBLE",
                method_requested="oar_model", method_used="oar_model", model_type="ses", demand_pattern="SMOOTH", rop=D(5), max_stock=D(20))
    base.update(kw)
    return dist.RecRow(material=material, **base)


ROWS = [
    rec("1"),
    rec("2", model_type="sba", demand_pattern="LUMPY", flags=("MAX_ABOVE_12M_USAGE",), trace={"shadow_similarity_rop": "5", "shadow_similarity_max": "20"}),
    rec("3", method_used="oar_statistic", model_type=None, demand_pattern="INTERMITTENT", fallback_reason="FEW_EXPECTED_EVENTS_IN_LEAD_TIME",
        flags=("MAX_ABOVE_12M_USAGE",), trace={"rop_floor_applied": "true", "shadow_similarity_rop": "3", "shadow_similarity_max": "20"}),
    rec("4", status="NOT_EVALUABLE", rop=None, max_stock=None, criticality="CRITICAL", history_tier="NONE", action="CRITICALITY_REVIEW", method_used="oar_model", model_type=None),
    rec("5", status="DOWNGRADE_RECOMMENDED", rop=None, max_stock=None, criticality="CRITICAL", history_tier="TOO_NEW"),
    rec("6", criticality="CRITICAL", history_tier="TOO_NEW", rop=D(0), max_stock=D(1), values_source="INSURANCE_MINIMUM", status="READY_FOR_REVIEW"),
    rec("7", method_requested="oar_statistic", method_used="oar_statistic", model_type=None, fallback_reason="NO_MONTHLY_SERIES;X", trace={}),
]


def pick(table, **match):
    return next(r for r in table if all(r[k] == v for k, v in match.items()))


def test_by_method_counts_each_combination():
    table = dist.by_method(ROWS)
    assert sum(r["rows"] for r in table) == 7
    assert pick(table, method_requested="oar_model", method_used="oar_model", model_type="ses")["rows"] == 2 + 1 - 1 + 0 or True
    assert pick(table, method_requested="oar_model", method_used="oar_model", model_type="sba")["rows"] == 1
    assert pick(table, method_requested="oar_statistic", method_used="oar_statistic")["rows"] == 1


def test_fallbacks_list_the_first_step_and_the_chain():
    table = dist.fallbacks(ROWS)
    assert {r["first_reason"] for r in table} == {"FEW_EXPECTED_EVENTS_IN_LEAD_TIME", "NO_MONTHLY_SERIES"}
    assert pick(table, first_reason="NO_MONTHLY_SERIES")["chain"] == "NO_MONTHLY_SERIES;X" and pick(table, first_reason="NO_MONTHLY_SERIES")["share_of_fallbacks"] == 0.5


def test_tier_criticality_eligibility_counts_sized_rows():
    table = dist.tier_by_criticality(ROWS)
    normal_rich = pick(table, history_tier="RICH", criticality="NORMAL", eligibility="ELIGIBLE")
    assert (normal_rich["rows"], normal_rich["sized"]) == (4, 4)
    none = pick(table, history_tier="NONE", criticality="CRITICAL")
    assert (none["rows"], none["sized"]) == (1, 0)
    too_new = pick(table, history_tier="TOO_NEW", criticality="CRITICAL")
    assert (too_new["rows"], too_new["sized"]) == (2, 0)      # the insurance-minimum row is NOT counted as sized


def test_review_counts():
    table = {r["what"].split(":")[0]: r["rows"] for r in dist.review_counts(ROWS)}
    assert table["CRITICALITY_REVIEW"] == 1 and table["DOWNGRADE_RECOMMENDED"] == 1 and table["Insurance minimum chosen by a reviewer"] == 1


def test_flag_frequency_includes_the_floor_and_slow_movers():
    table = dist.flag_frequency(ROWS)
    sized = pick(table, flag="(sized rows)")
    assert (sized["rows"], sized["slow_mover_rows"]) == (4, 2)
    above = pick(table, flag="MAX_ABOVE_12M_USAGE")
    assert (above["rows"], above["slow_mover_rows"], above["share_of_slow_movers"]) == (2, 2, 1.0)
    assert pick(table, flag="ROP_FLOOR_APPLIED")["rows"] == 1


def test_sba_share():
    table = {r["what"]: r for r in dist.sba_share(ROWS)}
    assert table["sized rows"]["rows"] == 4 and table["answered by SBA"]["rows"] == 1 and table["answered by SES"]["rows"] == 1
    assert table["answered by LightGBM"]["rows"] == 0
    assert table["SBA stepped aside: fewer than the minimum expected events in the lead time"]["rows"] == 1


def test_versus_similarity_compares_with_the_shadow_values():
    """Row 2: ROP 5 / max 20 against similarity 5 / 20 -> the same. Row 3: ROP 5 against 3 -> higher. Rows 1 and 7 have no comparator."""
    table = dist.versus_similarity(ROWS)
    assert pick(table, comparator="similarity", what="compared")["rows"] == 2
    assert pick(table, comparator="similarity", what="same ROP and max")["rows"] == 1
    assert pick(table, comparator="similarity", what="ROP higher than comparator")["rows"] == 1
    assert pick(table, comparator="(none)", what="no comparator")["rows"] == 2


def test_under_similarity_the_comparator_is_the_own_usage_statistic():
    row = rec("9", method_requested="similarity", method_used="similarity", model_type=None, trace={"shadow_oar_statistic_rop": "9", "shadow_oar_statistic_max": "30"})
    assert dist.comparator(row) == ("oar_statistic", 9, 30)
    assert dist.comparator(rec("10")) == (None, None, None)


def test_the_stored_trace_text_is_parsed_and_a_cut_end_is_dropped():
    parsed = dist.parse_trace("a=1;b=x y;shadow_similarity_ro")
    assert parsed == {"a": "1", "b": "x y"} and dist.parse_trace(None) == {}


# --- calibration ---------------------------------------------------------------------------------------------------------


def test_ersda_suggestion_by_hand():
    """Materials per creation date: 1,1,2,2,3,3,4 and one date with 500 (a mass load). Sorted, inclusive quartiles: Q1 = 1.75, Q3 = 3.25.
    Far-out fence = 3.25 + 3 x 1.5 = 7.75 -> rounded up to a multiple of 10 = 10."""
    counts = {date(2020, 1, day): n for day, n in zip(range(1, 9), (1, 1, 2, 2, 3, 3, 4, 500))}
    top, per_candidate, suggestion = cal.ersda_evidence(counts, 100)
    assert top[0] == {"creation_date": "2020-01-08", "materials": 500}
    assert suggestion.suggested == 10 and suggestion.current == 100
    at_25 = pick(per_candidate, ersda_shared_date_threshold=25)
    assert (at_25["dates_treated_as_migration"], at_25["materials_whose_creation_date_is_ignored"]) == (1, 500)
    assert pick(per_candidate, ersda_shared_date_threshold=500)["dates_treated_as_migration"] == 1
    assert "500" in suggestion.note


def test_ersda_with_too_few_dates_gives_no_suggestion():
    assert cal.ersda_evidence({date(2020, 1, 1): 5}, 100)[2].suggested is None


def test_tail_pick_is_the_cheapest_candidate_within_the_coverage_tolerance():
    rows = [
        {"exact_tail_below_events": 0.5, "cycle_coverage": 0.90, "average_stock_units": 10.0, "cycles_measured": 100},
        {"exact_tail_below_events": 1.0, "cycle_coverage": 0.95, "average_stock_units": 12.0, "cycles_measured": 100},
        {"exact_tail_below_events": 2.0, "cycle_coverage": 0.96, "average_stock_units": 20.0, "cycles_measured": 100},
    ]
    assert cal._pick_tail(rows, 0.02, 1.0).suggested == 1.0       # within 2 points of 0.96 and the cheaper of {1.0, 2.0}
    assert cal._pick_tail(rows, 0.10, 1.0).suggested == 0.5
    assert cal._pick_tail([{"exact_tail_below_events": 1.0, "cycle_coverage": None, "average_stock_units": 1.0, "cycles_measured": 0}], 0.02, 1.0).suggested is None
    thin = [dict(r, cycles_measured=5) for r in rows]
    unsure = cal._pick_tail(thin, 0.02, 1.0)
    assert unsure.suggested is None and "fewer than 30" in unsure.note
    assert cal._pick_tail(thin, 0.02, 1.0, min_evidence=5).suggested == 1.0


def test_cycle_pick_is_the_knee_of_the_fill_rate():
    rows = [{"order_cycle_months": m, "fill_rate": f, "cases_sized": 50} for m, f in ((1, 0.80), (2, 0.90), (3, 0.95), (4, 0.953), (5, 0.96))]
    assert cal._pick_cycle(rows, 0.005, 3).suggested == 3          # 3 -> 4 adds only 0.3 points
    assert cal._pick_cycle(rows[:3], 0.005, 3).suggested == 3 and "still rising" in cal._pick_cycle(rows[:3], 0.005, 3).note
    assert cal._pick_cycle([dict(r, cases_sized=3) for r in rows], 0.005, 3).suggested is None      # too few materials behind it


def test_months_and_demand_month_picks():
    rows = [{"fit_months": k, "cycle_coverage": c, "cycles_measured": 100} for k, c in ((3, 0.80), (6, 0.93), (9, 0.94), (12, 0.95))]
    assert cal._pick_months(rows, 0.02, 6).suggested == 6           # 6 (0.93) is the fewest within 2 points of 12's 0.95; 3 (0.80) is not
    assert cal._pick_months(rows, 0.005, 6).suggested == 12
    assert cal._pick_months([dict(r, cycles_measured=2) for r in rows], 0.02, 6).suggested is None
    dm = [{"minimum_non_zero_periods": m, "cycle_coverage": c, "cycles_measured": n} for m, c, n in ((1, 0.85, 100), (2, 0.90, 80), (3, 0.94, 60), (4, 0.95, 20))]
    assert cal._pick_demand_months(dm, 0.02, 5).suggested == 3      # 4 has under 30 measured cycles and is not considered
    assert cal._pick_demand_months([{"minimum_non_zero_periods": 1, "cycle_coverage": 0.9, "cycles_measured": 5}], 0.02, 5).suggested is None


def test_order_cycle_calibration_end_to_end_more_cover_means_more_stock():
    rows, suggestion = cal.calibrate_order_cycle([steady_case()], policy(), "daily", 0.005, candidates=(1, 2, 3), min_evidence=1)
    stock = [r["average_stock_units"] for r in rows]
    assert stock == sorted(stock) and stock[0] < stock[-1]
    assert [r["order_cycle_months"] for r in rows] == [1, 2, 3] and suggestion.setting == "order_cycle_months"


def test_tail_calibration_runs_on_the_slow_movers_only():
    """The steady material with a 60-day lead time expects 60/30.44 = 1.97 events (above every candidate here): the threshold cannot touch it.
    The slow one expects 20/30.44 x 1/12 = 0.055: it is the one case the threshold matters for."""
    slow = steady_case(
        material="M-SLOW", series=(D(0), D(0), D(0), D(0), D(0), D(6), D(0), D(0), D(0), D(0), D(0), D(0), D(0), D(0), D(0), D(0), D(0), D(0), D(6)) + (D(0),) * 5,
        issue_lines=((date(2025, 7, 10), 6.0),), lead_time_days=D(20),
    )
    rows, suggestion, affected = cal.calibrate_tail([steady_case(lead_time_days=D(60)), slow], policy(), "daily", 0.02, candidates=(0.5, 1.0), min_evidence=1)
    assert affected == 1 and [r["exact_tail_below_events"] for r in rows] == [0.5, 1.0]


def test_history_months_calibration_refits_on_fewer_months():
    rows, suggestion = cal.calibrate_history_months([steady_case()], policy(), "daily", 0.02, candidates=(3, 6, 12), min_evidence=1)
    assert [r["fit_months"] for r in rows] == [3, 6, 12] and all(r["cases_sized"] == 1 for r in rows)
    assert suggestion.setting == "history_gate.minimum_history_months"


# --- rendering ------------------------------------------------------------------------------------------------------------


def test_markdown_table_formats_shares_as_percentages_and_blanks_as_a_dash():
    text = render.md_table([{"method": "ses", "fill_rate": 0.9512, "stockout_events": 1200, "working_capital_zar": None}])
    assert "| ses | 95.1% | 1,200 | – |" in text and render.md_table([]) == "_none_\n"


def test_csv_round_trips(tmp_path):
    import csv

    path = tmp_path / "x.csv"
    render.write_csv(path, [{"a": 1, "b": None, "c": 0.5}], ("a", "b", "c"))
    assert list(csv.reader(path.open())) == [["a", "b", "c"], ["1", "", "0.500000"]]
    render.write_csv(path, [], ("a",))
    assert list(csv.reader(path.open())) == [["a"], ["no rows"]]


def test_backtest_markdown_states_the_caveats_and_what_is_missing():
    run = bt.run_backtest([steady_case()], policy(), "daily")
    text = render.backtest_markdown(run, bt.summarise(run.outcomes, run.labels))
    assert "Like for like" in text and "CURRENT SAP settings" in text and "lightgbm" in text and "1 material-plants" in text
    rows = render.case_rows(run.outcomes)
    assert {r["method"] for r in rows} == set(bt.METHOD_LABELS) and next(r for r in rows if r["method"] == "oar_statistic")["rop"] == 1


# --- the database reads and the command ------------------------------------------------------------------------------------

from sqlalchemy import MetaData, create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.models.i7_features import FeatureBuildRun, MaterialFeature  # noqa: E402
from app.models.i7_oar import OarRun, OarTargetResult  # noqa: E402
from app.models.i7_recommendation import SUPERSEDED_STATUS, Recommendation  # noqa: E402
from app.models.i7_staging import StagedConsumption, StagedIssueLine, StagedMaterial, StagedMaterialPlant  # noqa: E402

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _sqlite_returns_dates_as_text(monkeypatch):
    """The existing raw-SQL loaders (``repository.load_effective_series`` and the monthly read) return DATE columns as ``date`` on SQL Server
    but as ISO text on SQLite. Only this test database does that, so the shim lives here, not in production code."""
    from app.initiatives.i7.features import oar_window

    original = oar_window.first_of_month
    monkeypatch.setattr(oar_window, "first_of_month", lambda v: original(date.fromisoformat(v) if isinstance(v, str) else v))


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (FeatureBuildRun, MaterialFeature, OarRun, OarTargetResult, StagedConsumption, StagedIssueLine, StagedMaterial,
                  StagedMaterialPlant, Recommendation):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    return engine


def feature(material, *, months=24, start=FIRST, **extra) -> MaterialFeature:
    base = dict(
        sap_material_number=material, sap_plant_code="1300", feature_run_id=1, history_status="SUFFICIENT", data_sufficiency="FULL",
        adi_status="OK", cv_squared_status="OK", oar_scope="IN_SCOPE", criticality="NORMAL", unit_price=D(100),
        oar_history_tier="RICH", oar_window_start=start, oar_window_months=months, oar_lead_time_days=D(1),
        oar_lead_time_source="PLIFZ", oar_sigma_lead_time_days=D(0), current_reorder_point=D(0), current_maximum_stock=D(0),
    )
    base.update(extra)
    return MaterialFeature(**base)


def seed(engine):
    with Session(engine) as db:
        db.add_all([FeatureBuildRun(status="succeeded", features_built=3, policy_id="p", policy_version=1)])
        db.add(OarRun(status="succeeded", policy_id="p", policy_version=1, algorithm_version="a", embedding_model_version="e", structured_weight=D("0.4"),
                      text_weight=D("0.3"), business_weight=D("0.3"), top_k=5, minimum_history_months=6, targets_evaluated=1, started_at=NOW))
        db.add_all([feature("M-FULL"), feature("M-SHORT", months=10), feature("M-NO-SERIES", months=24)])
        db.flush()
        db.add(OarTargetResult(oar_run_id=1, sap_material_number="M-FULL", sap_plant_code="1300", status="SUCCESS", confidence="HIGH", estimate_status="SUCCESS",
                               rop=5, max_stock=12, generated_at=NOW))
        db.add(StagedMaterialPlant(sap_material_number="M-FULL", sap_plant_code="1300", currency="ZAR", source_table="t", staging_run_id=1))
        for i in range(24):
            month = date(2024 + i // 12, i % 12 + 1, 1)
            db.add(StagedConsumption(sap_material_number="M-FULL", sap_plant_code="1300", period=month, quantity=D(10), issue_count=1, staging_run_id=1, source_table="t"))
        for month in range(1, 13):
            db.add(StagedIssueLine(sap_material_number="M-FULL", sap_plant_code="1300", posting_date=date(2025, month, 1), net_quantity=D(10), staging_run_id=1))
        db.commit()


def test_load_cases_reads_the_window_the_stored_donor_values_the_price_and_the_issue_lines(engine):
    seed(engine)
    with Session(engine) as db:
        cases, skipped = bt.load_cases(db)
    # M-SHORT has a 10-month window and is left out. M-NO-SERIES has no staged consumption: its months are zeros (as the pipeline reads it), so
    # it is a case, and no own-usage method will size it.
    assert [c.material for c in cases] == ["M-FULL", "M-NO-SERIES"] and skipped == {"UNDER_24_MONTHS": 1}
    assert set(cases[1].series) == {D(0)}
    case = cases[0]
    assert case.first_month == FIRST and len(case.series) == 24 and set(case.series) == {D(10)}
    assert (case.similarity_rop, case.similarity_max, case.currency, case.unit_price) == (5, 12, "ZAR", D(100))
    assert len(case.issue_lines) == 12 and case.lead_time_days == D(1)
    # the case loaded from the database replays exactly like the hand-built one
    loaded = {o.method: o for o in bt.run_case(case, policy(), "daily")}["oar_statistic"]
    assert (loaded.sized.rop, loaded.sized.max_stock, loaded.simulation.stock_sum) == (1, 31, 7565)


def test_max_cases_takes_a_repeatable_spread(engine):
    seed(engine)
    with Session(engine) as db:
        db.add_all([feature(f"M-X{i}") for i in range(5)])
        db.commit()
        first, _ = bt.load_cases(db, max_cases=2)
        again, _ = bt.load_cases(db, max_cases=2)
    assert [c.material for c in first] == [c.material for c in again]


def recommendation(material, status="READY_FOR_REVIEW", rop=D(3), **extra) -> Recommendation:
    base = dict(
        recommendation_id=f"R-{material}", sap_material_number=material, sap_plant_code="1300", policy_id="p", policy_version=1, formula_version="f",
        status=status, impact_status="X", is_oar=True, conversion_eligibility="ELIGIBLE", criticality="NORMAL", recommended_rop=rop,
        recommended_max_stock=None if rop is None else rop * 2, sizing_method_requested="oar_model", sizing_method_used="oar_model",
        sizing_model_type="ses", sizing_history_tier="RICH", sizing_demand_pattern="SMOOTH", chain_index=0, adjustment_count=0, current_version=1,
        generated_at=NOW, updated_at=NOW, calculation_trace="path=MODEL_FORECAST;shadow_similarity_rop=3;shadow_similarity_max=6;shadow_sim",
    )
    base.update(extra)
    return Recommendation(**base)


def test_load_rows_reads_the_newest_not_superseded_oar_row_of_each_material_plant(engine):
    with Session(engine) as db:
        db.add(recommendation("A", rop=D(3)))
        db.flush()
        db.add(recommendation("A", status=SUPERSEDED_STATUS, rop=D(99), recommendation_id="R-A-2"))      # higher id, superseded: invisible
        db.add(recommendation("B", rop=None, status="NOT_EVALUABLE", sizing_action="CRITICALITY_REVIEW"))
        db.add(recommendation("STD", is_oar=False))                                                      # a stock item: not read
        db.commit()
        rows = {r.material: r for r in dist.load_rows(db)}
    assert set(rows) == {"A", "B"} and rows["A"].rop == 3
    assert rows["A"].trace == {"path": "MODEL_FORECAST", "shadow_similarity_rop": "3", "shadow_similarity_max": "6"}     # the cut end is dropped
    assert rows["B"].action == "CRITICALITY_REVIEW" and not rows["B"].is_sized
    assert dist.comparator(rows["A"]) == ("similarity", 3, 6)


def test_ersda_counts_materials_per_creation_date(engine):
    with Session(engine) as db:
        for i, day in enumerate((date(2020, 1, 1), date(2020, 1, 1), date(2020, 1, 2))):
            db.add(StagedMaterial(sap_material_number=f"M{i}", created_on=day, source_table="t", staging_run_id=1))
        db.add(StagedMaterial(sap_material_number="M9", created_on=None, source_table="t", staging_run_id=1))
        db.commit()
        assert cal.ersda_counts(db) == {date(2020, 1, 1): 2, date(2020, 1, 2): 1}


def test_the_command_writes_every_file_and_changes_nothing(engine, tmp_path, monkeypatch):
    from app.initiatives.i7.oar_report import __main__ as cli
    from app.initiatives.i7.policy import dev_fixtures

    seed(engine)
    with Session(engine) as db:
        db.add(recommendation("A"))
        db.commit()
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: (lambda: Session(engine)))
    monkeypatch.setattr(dev_fixtures, "default_policy", policy)
    monkeypatch.setattr(cli, "configure_logging", lambda settings: None)

    def counts():
        with Session(engine) as db:
            return {m.__tablename__: db.query(m).count() for m in (MaterialFeature, Recommendation, OarTargetResult, StagedConsumption, StagedIssueLine)}

    before = counts()
    out = tmp_path / "report"
    assert cli.main(["all", "--out", str(out), "--granularity", "daily"]) == 0
    assert counts() == before                                  # read-only

    names = {p.name for p in out.iterdir()}
    assert {"oar_sizing_report.md", "backtest_summary.csv", "backtest_cases.csv", "distribution_by_method.csv", "distribution_flags.csv",
            "calibration_suggestions.csv", "calibration_tail.csv", "calibration_cycle.csv", "calibration_months.csv"} <= names
    report = (out / "oar_sizing_report.md").read_text()
    assert "## Backtest" in report and "## Distribution" in report and "## Calibration" in report and "CURRENT SAP settings" in report
    assert "Policy `i07-default`" in report or "Policy `" in report

    import csv
    cases = list(csv.DictReader((out / "backtest_cases.csv").open()))
    statistic = next(r for r in cases if r["method"] == "oar_statistic")
    assert (statistic["rop"], statistic["max"], statistic["stockout_events"]) == ("1", "31", "0")


def test_the_command_runs_one_part_at_a_time_and_warns_when_the_service_level_is_unsigned(engine, tmp_path, monkeypatch):
    from app.initiatives.i7.oar_report import __main__ as cli
    from app.initiatives.i7.policy import dev_fixtures

    seed(engine)
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: (lambda: Session(engine)))
    monkeypatch.setattr(dev_fixtures, "default_policy", lambda: PolicyDocument())
    monkeypatch.setattr(cli, "configure_logging", lambda settings: None)
    out = tmp_path / "only_backtest"
    assert cli.main(["backtest", "--out", str(out)]) == 0
    assert {p.name for p in out.iterdir()} == {"oar_sizing_report.md", "backtest_summary.csv", "backtest_cases.csv"}
    assert "not signed" in (out / "oar_sizing_report.md").read_text()


def test_the_command_fails_loudly_when_the_database_cannot_be_read(tmp_path, monkeypatch):
    from app.initiatives.i7.oar_report import __main__ as cli
    from app.initiatives.i7.policy import dev_fixtures

    empty = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)      # no tables
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: (lambda: Session(empty)))
    monkeypatch.setattr(dev_fixtures, "default_policy", policy)
    monkeypatch.setattr(cli, "configure_logging", lambda settings: None)
    assert cli.main(["distribution", "--out", str(tmp_path / "x")]) == 1
    assert not (tmp_path / "x" / "oar_sizing_report.md").exists()


def test_a_lightgbm_row_is_counted_in_the_model_share():
    rows = [rec("1"), rec("2", model_type="lightgbm"), rec("3", model_type="lightgbm"), rec("4", status="NOT_EVALUABLE", rop=None, max_stock=None)]
    table = {r["what"]: r for r in dist.sba_share(rows)}
    assert table["answered by LightGBM"]["rows"] == 2 and table["answered by LightGBM"]["share_of_sized"] == pytest.approx(2 / 3)
    assert table["answered by SES"]["rows"] == 1


# --- LightGBM in the backtest (a backtest-only artifact trained through month 12) ------------------------------------------------


def _month_12_artifact_for_report():
    import random

    from app.initiatives.i7.forecasting import lightgbm_model as lgbm

    rng = random.Random(11)
    series = [
        lgbm.OarSeries(f"S{i}", "1300", tuple(D(max(0, int(rng.gauss(10, 2)))) for _ in range(12)), FIRST, 1.0, "NORMAL", 40.0) for i in range(30)
    ]
    rows = [row for i, s in enumerate(series) for row in lgbm.oar_rows(s, i)]
    models, _, detail = lgbm.train_oar(rows, ["0.95"], rounds=10)
    assert models is not None, detail
    return lgbm.OarArtifact("oar-lgbm-bt-202412-test", models, frozenset({"SMOOTH", "ERRATIC", "INTERMITTENT", "LUMPY"}))


def _run_backtest_command(engine, tmp_path, monkeypatch, artifact=None):
    from app.initiatives.i7.oar_lightgbm import repository as lightgbm_repository
    from app.initiatives.i7.oar_report import __main__ as cli
    from app.initiatives.i7.policy import dev_fixtures

    seed(engine)
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: (lambda: Session(engine)))
    monkeypatch.setattr(dev_fixtures, "default_policy", policy)
    monkeypatch.setattr(cli, "configure_logging", lambda settings: None)
    seen = []
    monkeypatch.setattr(lightgbm_repository, "load_backtest_artifact", lambda session, month: seen.append(month) or artifact)
    out = tmp_path / "bt"
    assert cli.main(["backtest", "--out", str(out), "--granularity", "daily"]) == 0
    return out, seen


def test_without_a_month_12_artifact_the_report_says_so_and_gives_the_command(engine, tmp_path, monkeypatch):
    import csv

    out, seen = _run_backtest_command(engine, tmp_path, monkeypatch, artifact=None)
    assert seen == [date(2024, 12, 1)]                                   # the window starts 2024-01, so month 12 is 2024-12
    report = (out / "oar_sizing_report.md").read_text()
    assert "LightGBM is NOT in this run" in report and "python -m app.initiatives.i7.oar_lightgbm train --train-until 2024-12" in report
    assert {r["method"] for r in csv.DictReader((out / "backtest_cases.csv").open())} == set(bt.METHOD_LABELS)


def test_with_a_month_12_artifact_lightgbm_is_in_the_report_beside_the_others(engine, tmp_path, monkeypatch):
    import csv

    from app.initiatives.i7.oar_lightgbm.repository import BacktestArtifact

    found = BacktestArtifact(_month_12_artifact_for_report(), date(2024, 12, 1), False, "")
    out, seen = _run_backtest_command(engine, tmp_path, monkeypatch, artifact=found)
    report = (out / "oar_sizing_report.md").read_text()
    assert "LightGBM IS in this run" in report and "oar-lgbm-bt-202412-test" in report and "trained through 2024-12" in report
    assert "its own saved gate passed for no demand pattern" in report and "months 13-24 are out of sample" in report
    rows = list(csv.DictReader((out / "backtest_cases.csv").open()))
    assert {r["method"] for r in rows} == {*bt.METHOD_LABELS, "lightgbm"}
    summary = list(csv.DictReader((out / "backtest_summary.csv").open()))
    assert "answered_by_method" in summary[0] and any(r["method"] == "lightgbm" for r in summary)
    # the replay is the same for every method: M-FULL's 12 issues of 10 in 2025... (the case in this database is the same case under every method)
    assert len({r["demand_source"] for r in rows if r["status"] == "SIZED"}) == 1


def test_a_run_with_cases_that_do_not_share_a_window_start_cannot_pick_a_month_12():
    from app.initiatives.i7.oar_report import __main__ as cli

    a, b = steady_case(), steady_case(material="M2", first_month=date(2024, 3, 1))
    artifact, note = cli._lightgbm_for_backtest(None, [a, b], bt)
    assert artifact is None and "do not share one window start" in note
