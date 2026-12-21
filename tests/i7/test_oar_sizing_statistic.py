"""``oar_statistic``: B1 (normal approximation), B2 (compound-Poisson), Max per A5, Section D and the blockers.

Every expected figure was worked out by hand (from the stated inputs and the standard normal quantile, with plain
``math``), not read back from the implementation. Service levels are the test's own, illustrative: no business decision.
"""

from decimal import Decimal

import pytest

from app.core.criticality import CriticalityTier
from app.initiatives.i7.oar.sizing import MaterialContext, SizingStatus, StatisticSizer, sizer_for_policy
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy

D = Decimal
LEVELS = {"CRITICAL": 0.98, "IMPACT": 0.90, "INSURANCE": 0.90, "NORMAL": 0.95, "DORMANT": 0.85, "CAPITAL": 0.95}


def policy(levels=LEVELS, **sizing) -> PolicyDocument:
    matrix = tuple((ServiceLevelKey(criticality=CriticalityTier(tier), circuit=None), level) for tier, level in levels.items())
    return PolicyDocument(
        service_level=ServiceLevelPolicy(matrix=matrix),
        oar_sizing=OarSizingPolicy(method="oar_statistic", **sizing),
    )


def context(**overrides) -> MaterialContext:
    """A SMOOTH, RICH, NORMAL-criticality material: 10 units a month (sigma 3) over 24 months, 45 day lead time."""
    base = dict(
        material="1000000001", plant="1300", criticality="NORMAL", history_status="SUFFICIENT",
        history_tier="RICH", age_source="ASSUMED", window_months=24, demand_months=24, issue_events=24,
        total_qty=D(240), mean_monthly_qty=D(10), std_monthly_qty=D(3), mean_nonzero_qty=D(10), std_nonzero_qty=D(3),
        adi=D(1), cv_squared=D("0.09"), demand_pattern="SMOOTH", mean_issue_size=D(10), p75_issue_size=D(12),
        max_issue_size=D(20), issue_size_source="ISSUE_LINES", lead_time_days=D(45), lead_time_source="PLIFZ",
        sigma_lead_time_days=D("13.5"),
    )
    base.update(overrides)
    return MaterialContext(**base)


def size(ctx, pol=None):
    return StatisticSizer().size(ctx, pol or policy())


def cover(result) -> Decimal:
    return Decimal(result.trace["variability_cover"])


# --- B1: SMOOTH and ERRATIC, normal approximation ------------------------------------------------------------------


def test_b1_smooth_material_by_hand():
    """z(95%) = 1.644854, Lm = 45/30.44 = 1.47832, sigma_Lm = 13.5/30.44 = 0.44350.
    cover = z x sqrt(Lm x 9 + 100 x sigma_Lm^2) = 9.4452; E[LTD] = 14.7832; ROP = ceil(24.2284) = 25.
    Max = 25 + max(ceil(10 x 3), ceil(10)) = 55."""
    result = size(context())
    assert result.status is SizingStatus.SIZED
    assert (result.rop, result.max_stock, result.safety_stock) == (25, 55, 0)
    assert cover(result) == pytest.approx(D("9.4452"), abs=D("0.0001"))
    assert result.trace["path"] == "NORMAL_APPROXIMATION"
    assert D(result.trace["z_factor"]) == D("1.644854")
    assert result.review_flags == () and result.action is None and result.blocking_reason is None


def test_b1_erratic_takes_the_same_path():
    assert size(context(demand_pattern="ERRATIC")).trace["path"] == "NORMAL_APPROXIMATION"


def test_the_variability_cover_is_inside_the_rop_and_safety_stock_is_zero():
    result = size(context())
    assert result.safety_stock == 0
    assert result.rop == int((D(result.trace["expected_lead_time_demand"]) + cover(result)).to_integral_value(rounding="ROUND_CEILING"))


# --- B2: compound-Poisson ------------------------------------------------------------------------------------------


LINER = dict(
    criticality="CRITICAL", history_status="COLD_START", history_tier="SPARSE", window_months=12, demand_months=2,
    issue_events=2, total_qty=D(2), mean_monthly_qty=D(2) / 12, std_monthly_qty=D("0.3892494720807615"),
    mean_nonzero_qty=D(1), std_nonzero_qty=D(0), adi=D(6), cv_squared=D(0), demand_pattern="INTERMITTENT",
    mean_issue_size=D(1), issue_size_source="MONTHLY_AVERAGE", lead_time_days=D(31), sigma_lead_time_days=D("9.3"),
)


def test_b2_the_pump_liner_by_hand():
    """CRITICAL, 2 issues of 1 unit in a 12 month window, 31 day lead time, illustrative 98% (z = 2.053749).
    Lm = 31 / 30.44 = 1.018397, p = 12 / 2 = 6, lambda = Lm / p = 0.169733 demand events expected in the lead time, mu = 1, sigma = 0.
    That is under 1 event, so the normal approximation is not used for the ROP: it would give raw 0.16973 + 0.84612 = 1.01585, rounded
    up to 2, although P(N <= 1) = e^-0.169733 x (1 + 0.169733) = 0.98713 >= 0.98 (and P(N = 0) = 0.84392 is not). So k = 1 event,
    each of 1 unit: ROP = 1 (it covers 98.7% of lead times; 2 would cover 99.93%).
    Monthly mean 2/12: Max = 1 + max(ceil(0.5), ceil(1)) = 2, which is not above 12 months of its own use (2)."""
    result = size(context(**LINER))
    assert result.status is SizingStatus.SIZED
    assert (result.rop, result.max_stock, result.safety_stock) == (1, 2, 0)
    t = result.trace
    assert t["path"] == "COMPOUND_POISSON_EXACT_TAIL"
    assert D(t["lambda_lead_time"]) == pytest.approx(D("0.169733"), abs=D("0.000001"))
    assert (t["events_k"], t["tail_quantile"]) == ("1", "1")
    assert D(t["tail_probability"]) == pytest.approx(D("0.987126"), abs=D("0.000001"))
    assert D(t["z_factor"]) == D("2.053749") and t["service_level"] == "0.98"
    # the normal approximation is kept beside it, so the artefact can be seen
    assert D(t["normal_approximation_rop_raw"]) == pytest.approx(D("1.01585"), abs=D("0.00001"))
    assert t["normal_approximation_rop"] == "2"
    assert D(t["normal_approximation_cover"]) == pytest.approx(D("0.84612"), abs=D("0.00001"))
    assert (t["order_cycle_term"], t["issue_size_term"]) == ("1", "1")
    assert result.review_flags == ("CRITICALITY_REVIEW",) and result.action == "CRITICALITY_REVIEW"
    assert (result.history_tier, result.demand_pattern, result.issue_size_source) == ("SPARSE", "INTERMITTENT", "MONTHLY_AVERAGE")


def test_the_exact_tail_is_only_used_below_the_policy_threshold():
    """With the threshold under the liner's 0.17 events the old behaviour comes back: ROP 2, Max 3, flagged against its use."""
    result = size(context(**LINER), policy(exact_tail_below_events=0.1))
    assert result.trace["path"] == "COMPOUND_POISSON" and (result.rop, result.max_stock) == (2, 3)
    assert result.review_flags == ("MAX_ABOVE_12M_USAGE", "CRITICALITY_REVIEW")


def test_b2_intermittent_rich_by_hand():
    """IMPACT at an illustrative 90%; 6 demand months in 24, mean 10, sigma 4; 60 day lead time.
    Lm = 1.97109, p = 4, lambda = 0.492773 (under 1, so the exact tail). P(N=0..3) = 0.61100, 0.30108, 0.07419, 0.01219.
    P(D <= 16) = 0.61100 + 0.30108 x F(1.5) + 0.07419 x F(-0.7071) + 0.01219 x F(-2.02) + ... = 0.9100 >= 0.90;
    P(D <= 15) = 0.8945 < 0.90 (F is the standard normal CDF). ROP = 16.
    Monthly mean 2.5: Max = 16 + max(ceil(7.5), ceil(10)) = 26."""
    ctx = context(
        criticality="IMPACT", demand_months=6, issue_events=6, total_qty=D(60), mean_monthly_qty=D("2.5"),
        std_monthly_qty=D("4.3"), mean_nonzero_qty=D(10), std_nonzero_qty=D(4), adi=D(4), cv_squared=D("0.16"),
        demand_pattern="INTERMITTENT", lead_time_days=D(60), sigma_lead_time_days=D(18),
    )
    result = size(ctx)
    assert (result.rop, result.max_stock, result.safety_stock) == (16, 26, 0)
    assert result.trace["path"] == "COMPOUND_POISSON_EXACT_TAIL" and result.review_flags == ()
    assert D(result.trace["tail_probability"]) == pytest.approx(D("0.9099"), abs=D("0.0001"))
    assert result.trace["normal_approximation_rop"] == "15"


def test_b2_with_many_expected_events_keeps_the_normal_cover_by_hand():
    """14 demand months in 24 (p = 24/14 = 1.7143), mean 10, sigma 4, 60 day lead time (Lm = 1.97109), IMPACT at 90% (z = 1.281552):
    lambda = 1.97109 / 1.7143 = 1.1498, not under 1, so the normal cover stays: cover = z x sqrt(1.1498 x 116) = 14.80;
    E[LTD] = 11.498; ROP = ceil(26.30) = 27."""
    ctx = context(
        criticality="IMPACT", demand_months=14, issue_events=14, total_qty=D(140), mean_monthly_qty=D("5.8333"),
        std_monthly_qty=D("5.5"), mean_nonzero_qty=D(10), std_nonzero_qty=D(4), adi=D("1.7143"), cv_squared=D("0.16"),
        demand_pattern="INTERMITTENT", lead_time_days=D(60), sigma_lead_time_days=D(18),
    )
    result = size(ctx)
    assert result.trace["path"] == "COMPOUND_POISSON" and "tail_quantile" not in result.trace
    assert D(result.trace["lambda_lead_time"]) == pytest.approx(D("1.149803"), abs=D("0.000001"))
    assert D(result.trace["variability_cover"]) == pytest.approx(D("14.8"), abs=D("0.1"))
    assert result.rop == 27


def test_b2_one_demand_month_has_no_spread_and_says_so():
    """5 units in one month of 12; NORMAL at an illustrative 85% (z = 1.036433); 30.44 day lead time (Lm = 1).
    p = 12, lambda = 1/12 = 0.0833, mu = 5, sigma assumed 0. P(N = 0) = e^-0.0833 = 0.92004 >= 0.85, so the exact quantile is 0 --
    but a material with demand never has a ROP of 0 (every other path rounds a positive number up): ROP = 1, the floor, recorded.
    Monthly mean 5/12: Max = 1 + max(ceil(1.25), ceil(5)) = 6, above 12 months of use (5): flagged."""
    ctx = context(
        criticality="NORMAL", history_tier="SPARSE", window_months=12, demand_months=1, issue_events=1, total_qty=D(5),
        mean_monthly_qty=D(5) / 12, std_monthly_qty=None, mean_nonzero_qty=D(5), std_nonzero_qty=None,
        adi=D(12), cv_squared=None, demand_pattern="UNCLASSIFIED", mean_issue_size=D(5), lead_time_days=D("30.44"),
        sigma_lead_time_days=D("9.132"),
    )
    result = size(ctx, policy({**LEVELS, "NORMAL": 0.85}))
    assert (result.rop, result.max_stock, result.safety_stock) == (1, 6, 0)
    assert result.trace["sigma_nz_source"] == "ASSUMED_ZERO_SINGLE_DEMAND_MONTH"
    assert (result.trace["tail_quantile"], result.trace["rop_floor_applied"]) == ("0", "true")
    assert result.review_flags == ("MAX_ABOVE_12M_USAGE",)  # NORMAL: no criticality review


def test_lumpy_demand_takes_b2_and_says_monte_carlo_is_not_wired():
    result = size(context(demand_pattern="LUMPY", demand_months=20, mean_nonzero_qty=D(10), std_nonzero_qty=D(4)))
    assert result.trace["path"] == "COMPOUND_POISSON" and "Monte Carlo" in result.trace["lumpy_path"]


def test_a_rich_frequent_material_without_a_deviation_falls_to_b2_not_to_a_guess():
    result = size(context(std_monthly_qty=None))
    assert result.status is SizingStatus.SIZED and result.trace["path"] == "COMPOUND_POISSON"


def test_a_sparse_frequent_looking_material_still_takes_b2():
    assert size(context(history_tier="SPARSE", demand_pattern="SMOOTH")).trace["path"] == "COMPOUND_POISSON"


# --- Max (A5) -------------------------------------------------------------------------------------------------------


def test_max_follows_the_order_cycle_in_the_policy():
    """ROP 25. Cycle 6 months: ceil(10 x 6) = 60 -> Max 85. Cycle 1: ceil(10) = 10 vs issue 10 -> Max 35."""
    assert size(context(), policy(order_cycle_months=6)).max_stock == 85
    assert size(context(), policy(order_cycle_months=1)).max_stock == 35


def test_a_large_issue_lifts_max_above_the_cycle_term():
    assert size(context(mean_issue_size=D("47.2"))).max_stock == 25 + 48


def test_without_an_issue_size_max_uses_the_cycle_alone_and_says_so():
    result = size(context(mean_issue_size=None, issue_size_source=None))
    assert result.max_stock == 25 + 30 and result.trace["issue_size"] == "NOT_AVAILABLE"


@pytest.mark.parametrize("monthly", [D("0.001"), D("0.4"), D(10), D(250)])
def test_max_is_never_below_the_rop(monthly):
    result = size(context(mean_monthly_qty=monthly, mean_issue_size=None))
    assert result.max_stock >= result.rop
    assert result.trace["max_stock_floor"] == "ROP"


def test_the_usage_flag_names_the_months_from_the_policy_and_is_a_flag_not_a_cap():
    default = size(context())
    assert default.review_flags == ()  # 55 is under 12 x 10
    tight = size(context(), policy(max_cover_flag_months=5))  # 55 > 5 x 10
    assert tight.review_flags == ("MAX_ABOVE_5M_USAGE",)
    assert tight.max_stock == 55  # never capped


# --- Section D: no or too little history ---------------------------------------------------------------------------


@pytest.mark.parametrize("criticality", ["CRITICAL", "IMPACT", "INSURANCE"])
@pytest.mark.parametrize("tier", ["NONE", "TOO_NEW"])
def test_a_critical_material_with_no_usable_history_goes_to_a_reviewer_with_no_value(criticality, tier):
    result = size(context(criticality=criticality, history_tier=tier, window_months=4))
    assert result.status is SizingStatus.CRITICALITY_REVIEW and result.action == "CRITICALITY_REVIEW"
    assert (result.rop, result.max_stock, result.safety_stock) == (None, None, None)
    assert "production stopper" in result.detail and "insurance minimum" in result.detail
    assert (result.trace["insurance_min_rop"], result.trace["insurance_min_max"]) == ("0", "1")  # offered, not applied


def test_the_insurance_minimum_comes_from_the_policy():
    result = size(context(criticality="CRITICAL", history_tier="NONE"), policy(insurance_min_rop=1, insurance_min_max=3))
    assert (result.trace["insurance_min_rop"], result.trace["insurance_min_max"]) == ("1", "3")


def test_the_review_text_says_what_the_history_is():
    assert "No usage in the last 24 months" in size(context(criticality="CRITICAL", history_tier="NONE")).detail
    assert "Only 4 month(s)" in size(context(criticality="CRITICAL", history_tier="TOO_NEW", window_months=4)).detail


@pytest.mark.parametrize("criticality", ["NORMAL", "DORMANT", "CAPITAL", None, "SOMETHING"])
def test_a_non_qualifying_material_that_is_too_new_is_not_evaluable_with_the_reason(criticality):
    result = size(context(criticality=criticality, history_tier="TOO_NEW", window_months=4))
    assert result.status is SizingStatus.NOT_EVALUABLE and result.blocking_reason == "INSUFFICIENT_HISTORY"
    assert "re-evaluated automatically once the window reaches 6 months" in result.detail
    assert (result.rop, result.max_stock) == (None, None) and result.action is None


def test_a_non_qualifying_material_with_no_usage_is_not_evaluable_too():
    result = size(context(criticality="NORMAL", history_tier="NONE"))
    assert (result.status, result.blocking_reason) == (SizingStatus.NOT_EVALUABLE, "INSUFFICIENT_HISTORY")
    assert "no usage" in result.detail


def test_the_months_in_the_reason_come_from_the_history_gate_policy():
    from app.initiatives.i7.policy.thresholds import HistoryGatePolicy

    pol = policy().model_copy(update={"history_gate": HistoryGatePolicy(minimum_history_months=9)})
    assert "reaches 9 months" in size(context(criticality="NORMAL", history_tier="TOO_NEW"), pol).detail


def test_sparse_history_is_sized_and_a_critical_one_is_flagged_for_review():
    sparse = dict(history_tier="SPARSE", demand_months=2, issue_events=2, mean_nonzero_qty=D(10), std_nonzero_qty=D(2),
                  demand_pattern="INTERMITTENT", mean_monthly_qty=D("0.8333"), total_qty=D(20), window_months=24)
    normal = size(context(criticality="NORMAL", **sparse))
    critical = size(context(criticality="CRITICAL", **sparse))
    assert normal.status is critical.status is SizingStatus.SIZED
    assert "CRITICALITY_REVIEW" not in normal.review_flags and normal.action is None
    assert "CRITICALITY_REVIEW" in critical.review_flags and critical.action == "CRITICALITY_REVIEW"


@pytest.mark.parametrize("tier", ["MISSING_DATA", None])
def test_an_unusable_window_or_a_missing_tier_fails_closed(tier):
    result = size(context(history_tier=tier, criticality="CRITICAL"))
    assert (result.status, result.blocking_reason) == (SizingStatus.NOT_EVALUABLE, "INCOMPLETE_HISTORY_WINDOW")
    assert result.rop is None


# --- The blockers --------------------------------------------------------------------------------------------------


def test_an_unsigned_service_level_is_service_level_unset_and_no_value():
    result = StatisticSizer().size(context(), PolicyDocument(oar_sizing=OarSizingPolicy(method="oar_statistic")))
    assert (result.status, result.blocking_reason) == (SizingStatus.NOT_EVALUABLE, "SERVICE_LEVEL_UNSET")
    assert (result.rop, result.max_stock, result.safety_stock) == (None, None, None)


@pytest.mark.parametrize("criticality", [None, "WEIRD", "OBSOLETE"])
def test_a_criticality_the_matrix_cannot_answer_is_service_level_unset_not_a_default(criticality):
    result = size(context(criticality=criticality))
    assert (result.status, result.blocking_reason) == (SizingStatus.NOT_EVALUABLE, "SERVICE_LEVEL_UNSET")


def test_a_matrix_silent_on_this_tier_does_not_borrow_another():
    result = size(context(criticality="CRITICAL"), policy({"NORMAL": 0.95}))
    assert result.blocking_reason == "SERVICE_LEVEL_UNSET"


@pytest.mark.parametrize("days", [None, D(0)])
def test_no_lead_time_is_not_evaluable(days):
    result = size(context(lead_time_days=days, lead_time_source="NONE"))
    assert (result.status, result.blocking_reason) == (SizingStatus.NOT_EVALUABLE, "NOT_EVALUABLE_LEAD_TIME")


def test_a_missing_lead_time_spread_uses_the_policy_factor_and_says_so():
    result = size(context(sigma_lead_time_days=None))
    assert (result.rop, result.max_stock) == (25, 55)  # the same as 0.3 x 45 = 13.5
    assert result.trace["sigma_lead_time_source"] == "POLICY_FACTOR"


def test_no_usage_statistics_is_not_evaluable():
    assert size(context(mean_monthly_qty=None)).blocking_reason == "NOT_EVALUABLE_INSUFFICIENT_DEMAND"
    result = size(context(history_tier="SPARSE", demand_months=0, mean_nonzero_qty=None, std_nonzero_qty=None))
    assert result.blocking_reason == "NOT_EVALUABLE_INSUFFICIENT_DEMAND"


# --- Contract ------------------------------------------------------------------------------------------------------


def test_the_result_names_what_was_asked_and_what_answered_and_carries_the_inputs_it_used():
    result = size(context())
    assert (result.method_requested, result.method_used, result.model_type, result.fallback_reason) == (
        "oar_statistic", "oar_statistic", None, None,
    )
    assert (result.history_tier, result.demand_pattern, result.lead_time_source, result.age_source) == (
        "RICH", "SMOOTH", "PLIFZ", "ASSUMED",
    )
    assert result.confidence is None  # not graded in Phase 2


def test_it_is_deterministic_and_does_not_read_donors():
    from tests.i7.test_oar_similarity import neighbour_with

    with_donors = context(neighbours=(neighbour_with("0.9", 1, 99, 999),))
    assert size(context()) == size(context()) == size(with_donors)


def test_every_threshold_is_the_policys_not_a_literal():
    base = size(context())
    pol = policy().model_copy(update={"lead_time": policy().lead_time.model_copy(update={"days_per_month": 30.0})})
    shifted = size(context(), pol)
    assert shifted.trace["lead_time_months"] != base.trace["lead_time_months"]


def test_the_registry_reaches_it_from_the_policy():
    assert isinstance(sizer_for_policy(policy()), StatisticSizer)


# --- the exact tail ------------------------------------------------------------------------------------------------


def test_the_tail_rop_is_never_below_one_for_a_material_with_demand():
    ctx = context(**{**LINER, "demand_months": 1, "mean_nonzero_qty": D("0.5"), "std_nonzero_qty": None, "mean_issue_size": D("0.5")})
    result = size(ctx)
    assert result.rop >= 1 and result.max_stock >= result.rop


def test_a_higher_service_level_never_lowers_the_tail_rop():
    rops = [size(context(**LINER), policy({**LEVELS, "CRITICAL": level})).rop for level in (0.5, 0.8, 0.95, 0.98, 0.999, 0.99999)]
    assert rops == sorted(rops)
    assert rops[0] == 1 and rops[-1] >= 2


def test_the_threshold_is_the_policys_and_both_sides_of_it_are_exercised():
    ctx = context(**LINER)  # lambda 0.169733
    assert size(ctx, policy(exact_tail_below_events=0.17)).trace["path"] == "COMPOUND_POISSON_EXACT_TAIL"
    assert size(ctx, policy(exact_tail_below_events=0.169)).trace["path"] == "COMPOUND_POISSON"
