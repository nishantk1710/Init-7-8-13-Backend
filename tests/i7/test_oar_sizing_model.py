"""``oar_model`` (SES and SBA): C0 (forecast to ROP), C1 (auto selection), the fallback chain and the C4 guards.

Expected figures are worked out by hand or with plain ``math`` from the stated series, not read back from the sizer. Alpha is
fixed with a one-value grid wherever the arithmetic is being checked, and chosen from the grid where selection is. Service
levels are the test's own, illustrative.
"""

import math
from datetime import date
from decimal import Decimal
from statistics import stdev

import pytest

from app.core.criticality import CriticalityTier
from app.initiatives.i7.forecasting import ses
from app.initiatives.i7.oar.sizing import MaterialContext, ModelSizer, SizingStatus, StatisticSizer, sizer_for_policy
from app.initiatives.i7.oar.sizing import model as model_module
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy

D = Decimal
LEVELS = {"CRITICAL": 0.98, "IMPACT": 0.90, "INSURANCE": 0.90, "NORMAL": 0.95, "DORMANT": 0.85, "CAPITAL": 0.95}
SMOOTH_12 = [4, 6, 5, 7, 6, 8, 7, 9, 8, 10, 9, 11]
SLOW_12 = [0, 3, 0, 0, 4, 0, 0, 0, 2, 0, 5, 0]


def policy(levels=LEVELS, **sizing) -> PolicyDocument:
    matrix = tuple((ServiceLevelKey(criticality=CriticalityTier(t), circuit=None), v) for t, v in levels.items())
    sizing.setdefault("model_type", "auto")
    return PolicyDocument(
        service_level=ServiceLevelPolicy(matrix=matrix),
        oar_sizing=OarSizingPolicy(method="oar_model", **sizing),
    )


def ctx(values=SMOOTH_12, **overrides) -> MaterialContext:
    """A RICH, SMOOTH, NORMAL material by default; the statistics are those of ``values``."""
    nonzero = [v for v in values if v]
    base = dict(
        material="1000000001", plant="1300", criticality="NORMAL", history_status="SUFFICIENT", history_tier="RICH",
        age_source="ASSUMED", window_months=len(values), demand_months=len(nonzero), issue_events=len(nonzero),
        total_qty=D(sum(values)), mean_monthly_qty=D(sum(values)) / len(values),
        std_monthly_qty=D(str(stdev(values))) if len(values) > 1 else None,
        mean_nonzero_qty=D(sum(nonzero)) / len(nonzero) if nonzero else None,
        std_nonzero_qty=D(str(stdev(nonzero))) if len(nonzero) > 1 else None,
        demand_pattern="SMOOTH", mean_issue_size=D(9), issue_size_source="ISSUE_LINES",
        lead_time_days=D("30.44"), lead_time_source="PLIFZ", sigma_lead_time_days=D("9.132"),
        monthly_qty=tuple(D(v) for v in values),
    )
    base.update(overrides)
    return MaterialContext(**base)


def size(context, pol=None):
    return ModelSizer().size(context, pol or policy(ses_alpha_grid=(D("0.3"),), sba_alpha_grid=(D("0.1"),)))


# --- C2a: SES ------------------------------------------------------------------------------------------------------


def test_ses_by_hand_with_a_fixed_alpha():
    """Series 4,6,5,7,6,8,7,9,8,10,9,11 at alpha 0.3: levels 4, 4.6, 4.72, 5.504, 5.5528, 6.38696, ... 9.226542.
    One-step errors (11 of them): 2, 0.4, 2.28, 0.596, 2.4170, 0.6919, 2.4843, 0.7390, 2.5173, 0.7621, 2.5335 -> RMSE 1.81135.
    NORMAL at an illustrative 95% (z = 1.644854), 30.44 day lead time (Lm = 1), sigma_Lm = 9.132 / 30.44 = 0.3.
    cover = z x sqrt(Lm x sigma_e^2 + F^2 x sigma_Lm^2) = 1.644854 x sqrt(3.28104 + 7.66200) = 5.44111.
    ROP = ceil(9.22654 + 5.44111) = ceil(14.66765) = 15. Max = 15 + max(ceil(9.22654 x 3) = 28, ceil(9)) = 43."""
    result = size(ctx())
    assert result.status is SizingStatus.SIZED
    assert (result.rop, result.max_stock, result.safety_stock) == (15, 43, 0)
    assert (result.method_used, result.model_type, result.fallback_reason) == ("oar_model", "ses", None)
    t = result.trace
    assert t["model"] == "ses" and D(t["alpha"]) == D("0.3")
    assert D(t["forecast_monthly"]) == pytest.approx(D("9.226542"), abs=D("0.000001"))
    assert t["error_points"] == "11"
    assert D(t["sigma_e"]) == pytest.approx(D("1.811347"), abs=D("0.000001"))
    assert D(t["variability_cover"]) == pytest.approx(D("5.44111"), abs=D("0.00001"))
    assert D(t["demand_error_cover"]) == pytest.approx(D("1.644854") * D("1.811347"), abs=D("0.00001"))  # z x sigma_e x sqrt(Lm)
    assert t["path"] == "MODEL_FORECAST" and t["statistic_rop"] == "13" and result.review_flags == ()


def test_ses_picks_alpha_from_the_policy_grid_by_one_step_absolute_error():
    values = [D(v) for v in SMOOTH_12]

    def mae(alpha):
        level, total = values[0], D(0)
        for v in values[1:]:
            total += abs(v - level)
            level = alpha * v + (1 - alpha) * level
        return total

    grid = tuple(D(g) for g in ("0.1", "0.5", "0.9"))
    best = min(grid, key=lambda a: (mae(a), a))
    assert size(ctx(), policy(ses_alpha_grid=grid)).trace["alpha"] == str(best)
    # the full existing grid: brute force, ties to the smaller alpha
    full = ses.ALPHA_GRID
    assert size(ctx(), policy()).trace["alpha"] == str(min(full, key=lambda a: (mae(a), a)))


def test_a_tie_between_alphas_goes_to_the_smaller():
    constant = [7] * 12  # every alpha fits it perfectly
    assert size(ctx(constant, std_monthly_qty=D(0)), policy()).trace["alpha"] == "0.05"


# --- C2b: SBA ------------------------------------------------------------------------------------------------------


def sba_ctx(**overrides):
    base = dict(history_tier="SPARSE", demand_pattern="INTERMITTENT", mean_issue_size=D("3.5"))
    base.update(overrides)
    return ctx(SLOW_12, **base)


def test_sba_by_hand_with_a_fixed_alpha():
    """Series 0,3,0,0,4,0,0,0,2,0,5,0 at alpha 0.1 (see test_forecasters_shared_recurrence for the states):
    final z = 3.191, p = 2.261, F = 0.95 x 3.191 / 2.261 = 1.340756. In-sample forecasts exist from month 6 (after the second
    event): 1.4024, 1.4024, 1.4024, 1.4024, 1.2404, 1.2404, 1.3408 against 0,0,0,2,0,5,0 -> 7 errors, RMSE 1.841118.
    NORMAL 95%, Lm = 1, sigma_Lm = 0.3: cover = 1.644854 x sqrt(1.841118^2 + 1.340756^2 x 0.09) = 3.09980.
    ROP = ceil(1.340756 + 3.09980) = ceil(4.44055) = 5. Max = 5 + max(ceil(4.0223) = 5, ceil(3.5) = 4) = 10.
    (The threshold is lowered here only so the few-expected-events guard, tested below, does not take this case.)"""
    result = size(ctx(SLOW_12, history_tier="SPARSE", demand_pattern="INTERMITTENT", mean_issue_size=D("3.5")),
                  policy(sba_alpha_grid=(D("0.1"),), exact_tail_below_events=0.1))
    assert result.status is SizingStatus.SIZED
    assert (result.rop, result.max_stock, result.safety_stock) == (5, 10, 0)
    assert (result.method_used, result.model_type, result.fallback_reason) == ("oar_model", "sba", None)
    t = result.trace
    assert t["model"] == "sba" and D(t["alpha"]) == D("0.1") and t["demand_events"] == "4"
    assert (D(t["z_final"]), D(t["p_final"])) == (D("3.191"), D("2.261"))
    assert D(t["forecast_monthly"]) == pytest.approx(D("1.340756"), abs=D("0.000001"))
    assert t["error_points"] == "7"
    assert D(t["sigma_e"]) == pytest.approx(D("1.841118"), abs=D("0.000001"))
    assert D(t["variability_cover"]) == pytest.approx(D("3.0998"), abs=D("0.0001"))
    assert t["statistic_rop"] == "5" and result.review_flags == ()  # the statistic, with the same policy: cover 3.5426, ROP ceil(4.709) = 5


def test_sba_with_many_expected_events_by_hand():
    """The same series with a 120 day lead time (Lm = 3.94218; sigma_L = 36 days, sigma_Lm = 1.18265): about 1.31 demand events are
    expected in the lead time, so the guard does not apply. cover = 1.644854 x sqrt(3.94218 x 1.841118^2 + 1.340756^2 x 1.18265^2) = 6.55411;
    ROP = ceil(1.340756 x 3.94218 + 6.55411) = ceil(11.8396) = 12. Max = 12 + max(5, 4) = 17."""
    result = size(sba_ctx(lead_time_days=D(120), sigma_lead_time_days=D(36)))
    assert result.method_used == "oar_model" and result.model_type == "sba"
    assert (result.rop, result.max_stock) == (12, 17)
    assert D(result.trace["expected_events_in_lead_time"]) == pytest.approx(D("1.314060"), abs=D("0.000001"))


def test_sba_alpha_comes_from_the_policy_grid():
    wide = size(sba_ctx(lead_time_days=D(120), sigma_lead_time_days=D(36)), policy(sba_alpha_grid=(D("0.2"),)))
    assert D(wide.trace["alpha"]) == D("0.2")
    # the existing criterion: the alpha whose final rate is closest to the mean demand (0.2 here, by hand: |rate - 1.1667|)
    assert D(size(sba_ctx(lead_time_days=D(120), sigma_lead_time_days=D(36)), policy()).trace["alpha"]) == D("0.2")


def test_all_zeros_but_one_demand_cannot_be_modelled_and_falls_to_the_statistic():
    one = [0, 0, 0, 0, 5, 0, 0, 0, 0, 0, 0, 0]
    context = ctx(one, history_tier="SPARSE", demand_pattern="UNCLASSIFIED", std_nonzero_qty=None, mean_issue_size=D(5))
    result = size(context)
    assert result.method_used == "oar_statistic" and result.model_type is None
    assert result.fallback_reason == "SPARSE_UNDER_2_DEMAND_MONTHS"
    assert result.status is SizingStatus.SIZED and result.rop >= 1
    assert result.trace["fallback_from"] == "oar_model"
    # and the same series forced onto SBA is refused by its data rule, not fitted
    forced = size(context, policy(model_type="sba"))
    assert forced.method_used == "oar_statistic" and forced.fallback_reason == "SBA_NEEDS_2_DEMAND_MONTHS"


# --- C1: auto selection ---------------------------------------------------------------------------------------------


SMOOTH_24 = SMOOTH_12 * 2
SLOW_24 = SLOW_12 * 2
SPARSE_TWO = [0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0]
SPARSE_THREE = [0, 3, 0, 0, 4, 0, 0, 0, 2, 0, 0, 0]


@pytest.mark.parametrize(
    "tier,pattern,series,model",
    [
        ("RICH", "SMOOTH", SMOOTH_24, "ses"),
        ("RICH", "ERRATIC", SMOOTH_24, "ses"),
        ("RICH", "INTERMITTENT", SLOW_24, "sba"),
        ("RICH", "LUMPY", SLOW_24, "sba"),
        ("SPARSE", "INTERMITTENT", SPARSE_TWO, "sba"),
        ("SPARSE", "SMOOTH", SPARSE_THREE, "sba"),  # sparse takes SBA whatever its pattern
    ],
)
def test_auto_picks_the_model_by_pattern_and_tier(tier, pattern, series, model):
    context = ctx(series, history_tier=tier, demand_pattern=pattern, lead_time_days=D(240), sigma_lead_time_days=D(72))
    result = size(context)
    assert (result.model_type, result.method_used, result.fallback_reason) == (model, "oar_model", None)


def test_ses_needs_the_configured_number_of_months():
    short = ctx(SMOOTH_12[:8], history_tier="RICH")
    result = size(short)
    assert result.method_used == "oar_statistic" and result.fallback_reason == "SES_NEEDS_12_MONTHS"
    assert size(short, policy(ses_alpha_grid=(D("0.3"),), ses_min_effective_months=6)).model_type == "ses"


def test_an_unclassified_rich_material_falls_to_the_statistic():
    assert size(ctx(demand_pattern="UNCLASSIFIED")).fallback_reason == "PATTERN_UNCLASSIFIED"


def test_a_forced_model_type_is_used_where_its_data_rule_is_met():
    assert size(ctx(), policy(model_type="sba", exact_tail_below_events=0.1)).model_type == "sba"  # SBA on a smooth series
    sparse = ctx(SLOW_12, history_tier="SPARSE", demand_pattern="INTERMITTENT")
    assert size(sparse, policy(model_type="ses", exact_tail_below_events=0.1, ses_min_effective_months=12)).model_type == "ses"


# --- the fallback chain --------------------------------------------------------------------------------------------


def test_lightgbm_is_not_available_and_never_raises():
    asked = size(ctx(), policy(model_type="lightgbm", ses_alpha_grid=(D("0.3"),)))
    assert asked.model_type == "ses" and asked.method_used == "oar_model" and asked.fallback_reason == "LIGHTGBM_NOT_AVAILABLE"
    assert (asked.rop, asked.max_stock) == (15, 43)  # the model auto would have picked
    enabled = size(ctx(), policy(lightgbm_enabled=True, ses_alpha_grid=(D("0.3"),)))
    assert enabled.fallback_reason == "LIGHTGBM_NOT_AVAILABLE" and enabled.model_type == "ses"
    assert size(ctx()).fallback_reason is None  # not asked for, not mentioned


def test_every_step_down_the_chain_is_recorded_in_order():
    sparse = ctx([0, 0, 0, 0, 5, 0, 0, 0, 0, 0, 0, 0], history_tier="SPARSE", demand_pattern="UNCLASSIFIED",
                 std_nonzero_qty=None, mean_issue_size=D(5))
    result = size(sparse, policy(model_type="lightgbm"))
    assert result.fallback_reason == "LIGHTGBM_NOT_AVAILABLE;SPARSE_UNDER_2_DEMAND_MONTHS"
    assert result.trace["fallback_chain"] == result.fallback_reason
    assert (result.method_requested, result.method_used) == ("oar_model", "oar_statistic")


@pytest.mark.parametrize(
    "overrides,reason",
    [
        (dict(monthly_qty=None), "NO_MONTHLY_SERIES"),
        (dict(monthly_qty=tuple(D(v) for v in SMOOTH_12[:10])), "SERIES_LENGTH_MISMATCH"),
    ],
)
def test_a_missing_or_inconsistent_series_falls_back(overrides, reason):
    result = size(ctx(**overrides))
    assert result.method_used == "oar_statistic" and result.fallback_reason == reason and result.status is SizingStatus.SIZED


def test_too_few_error_points_falls_back():
    """The second event is at month 10, so SBA has forecasts for months 11 and 12 only: 2 error points of the 6 needed."""
    late = [0, 0, 0, 0, 0, 0, 0, 0, 3, 4, 0, 0]
    result = size(ctx(late, history_tier="SPARSE", demand_pattern="INTERMITTENT"), policy(exact_tail_below_events=0.1))
    assert result.method_used == "oar_statistic" and result.fallback_reason == "TOO_FEW_ERROR_POINTS_2_OF_6"
    # the number needed is the policy's
    relaxed = size(ctx(late, history_tier="SPARSE", demand_pattern="INTERMITTENT"), policy(exact_tail_below_events=0.1, min_error_points=2))
    assert relaxed.model_type == "sba"


def test_few_expected_events_in_the_lead_time_take_the_statistic_not_sba():
    result = size(sba_ctx())  # 4 demand months in 12, 30 day lead time: about 0.33 events expected
    assert result.method_used == "oar_statistic" and result.fallback_reason == "FEW_EXPECTED_EVENTS_IN_LEAD_TIME"
    assert D(result.trace["model_expected_events_in_lead_time"]) == pytest.approx(D("0.333333"), abs=D("0.000001"))
    assert result.trace["fallback_from"] == "oar_model"


def test_ses_is_not_subject_to_the_events_guard():
    short_lead = size(ctx(lead_time_days=D(10), sigma_lead_time_days=D(3)))
    assert short_lead.model_type == "ses" and short_lead.fallback_reason is None


# --- the pump liner through auto -----------------------------------------------------------------------------------


LINER = dict(
    criticality="CRITICAL", history_status="COLD_START", history_tier="SPARSE", demand_pattern="INTERMITTENT",
    mean_issue_size=D(1), issue_size_source="MONTHLY_AVERAGE", lead_time_days=D(31), sigma_lead_time_days=D("9.3"),
)


@pytest.mark.parametrize("series", [[0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0], [0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 1, 0]], ids=["events early", "events late"])
def test_the_pump_liner_through_auto_is_the_same_whenever_its_two_issues_fall(series):
    """Two issues of 1 unit in 12 months, 31 days, illustrative 98%. About 0.17 events are expected in the lead time, so SBA is not
    used and the exact statistic answers (ROP 1, covering 98.7%, Max 2) -- whether the two issues are early or late in the year.
    (Without the guard SBA would have given ROP 2 and Max 4 for the early case: the same overshoot as the normal cover.)"""
    result = size(ctx(series, **LINER), policy())
    assert (result.method_requested, result.method_used, result.model_type) == ("oar_model", "oar_statistic", None)
    assert result.fallback_reason == "FEW_EXPECTED_EVENTS_IN_LEAD_TIME"
    assert (result.status, result.rop, result.max_stock, result.safety_stock) == (SizingStatus.SIZED, 1, 2, 0)
    assert result.trace["path"] == "COMPOUND_POISSON_EXACT_TAIL" and result.trace["tail_quantile"] == "1"
    assert result.review_flags == ()
    assert result == size(ctx(series, **LINER), policy())  # deterministic


def test_without_the_guard_the_early_liner_would_have_been_rop_2_max_4():
    """By hand (alpha 0.2, the grid value closest to the mean: F = 0.9 x 1 / 2.2 = 0.40909; 7 forecasts, each against a 0 -> sigma_e = 0.40909;
    Lm = 1.018397, sigma_Lm = 0.305519): cover = 2.053749 x sqrt(1.018397 x 0.167355 + 0.167355 x 0.093342) = 0.88587; ROP = ceil(0.41662 + 0.88587) = 2;
    Max = 2 + max(ceil(1.227), 1) = 4."""
    early = ctx([0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0], **LINER)
    result = size(early, policy(exact_tail_below_events=0.1))
    assert result.model_type == "sba" and D(result.trace["alpha"]) == D("0.2")
    assert (result.rop, result.max_stock) == (2, 4)
    assert D(result.trace["variability_cover"]) == pytest.approx(D("0.88587"), abs=D("0.00001"))


# --- C4 guards ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [D(-3), D("NaN"), D("Infinity")])
def test_a_negative_or_non_finite_forecast_is_treated_as_zero_and_recorded(monkeypatch, bad):
    monkeypatch.setattr(model_module.ses, "fit_level", lambda values, alpha: bad)
    result = size(ctx())
    assert result.method_used == "oar_statistic"
    assert result.fallback_reason == "FORECAST_ZERO_WITH_RECENT_DEMAND"
    assert result.trace["model_forecast_clamped_to_zero"] == str(bad)


def test_a_zero_forecast_with_demand_in_the_last_12_months_falls_to_the_statistic(monkeypatch):
    monkeypatch.setattr(model_module.ses, "fit_level", lambda values, alpha: D(0))
    result = size(ctx())
    assert (result.method_used, result.fallback_reason, result.status) == (
        "oar_statistic", "FORECAST_ZERO_WITH_RECENT_DEMAND", SizingStatus.SIZED,
    )


def test_a_zero_forecast_without_recent_demand_falls_back_too_and_says_which():
    old_demand = [5, 6, 4, 7, 5, 6, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    zero = ctx([0] * 24, history_tier="RICH", demand_pattern="SMOOTH", std_monthly_qty=D(0))
    assert size(zero).fallback_reason == "FORECAST_ZERO"
    assert old_demand  # (a series with old demand has a small but non-zero SES level, so it is modelled)
    assert size(ctx(old_demand, demand_pattern="SMOOTH")).model_type == "ses"


def test_a_model_rop_far_from_the_statistic_is_flagged_never_overridden():
    """Model ROP 15. A context whose own statistics say 1 unit a month (statistic ROP 2): 15 > 3 x 2."""
    low = size(ctx(mean_monthly_qty=D(1), std_monthly_qty=D("0.1")))
    assert low.rop == 15 and low.trace["statistic_rop"] == "2"
    assert "MODEL_DIVERGES_FROM_STATISTIC" in low.review_flags
    # and the other way: statistic far above (mean 100, sigma 5 -> ROP about 130): 15 x 3 < 130
    high = size(ctx(mean_monthly_qty=D(100), std_monthly_qty=D(5)))
    assert high.rop == 15 and "MODEL_DIVERGES_FROM_STATISTIC" in high.review_flags


def test_the_divergence_boundary_is_strict_and_the_ratio_is_the_policys():
    """Statistic ROP 13, model ROP 15: 15 > 13 x r only when r < 1.1538..."""
    assert "MODEL_DIVERGES_FROM_STATISTIC" in size(ctx(), policy(ses_alpha_grid=(D("0.3"),), model_diverge_ratio=1.15)).review_flags
    assert "MODEL_DIVERGES_FROM_STATISTIC" not in size(ctx(), policy(ses_alpha_grid=(D("0.3"),), model_diverge_ratio=1.16)).review_flags
    assert "MODEL_DIVERGES_FROM_STATISTIC" not in size(ctx()).review_flags  # at 3: 15 is well inside 13/3 .. 13 x 3


def test_the_comparison_is_recorded_even_when_the_statistic_cannot_answer():
    result = size(ctx(std_monthly_qty=None, std_nonzero_qty=None, demand_months=0, mean_nonzero_qty=None))
    assert result.method_used == "oar_model"
    assert result.trace["statistic_rop"].startswith("NOT_AVAILABLE")


# --- Section D, the blockers and the shared rules --------------------------------------------------------------------


def test_section_d_is_the_same_under_this_method():
    critical = size(ctx(criticality="CRITICAL", history_tier="NONE", monthly_qty=None))
    assert (critical.status, critical.blocking_reason) == (SizingStatus.NOT_EVALUABLE, "INSUFFICIENT_HISTORY")   # no review step for a critical part
    assert (critical.rop, critical.max_stock, critical.method_used, critical.fallback_reason) == (None, None, "oar_model", None)
    blocked = size(ctx(criticality="NORMAL", history_tier="TOO_NEW", window_months=4))
    assert (blocked.status, blocked.blocking_reason) == (SizingStatus.NOT_EVALUABLE, "INSUFFICIENT_HISTORY")
    assert "re-evaluated automatically once the window reaches 6 months" in blocked.detail
    assert size(ctx(history_tier="MISSING_DATA")).blocking_reason == "INCOMPLETE_HISTORY_WINDOW"


def test_a_missing_input_is_a_blocker_not_a_fallback():
    unsigned = ModelSizer().size(ctx(), PolicyDocument(oar_sizing=OarSizingPolicy(method="oar_model")))
    assert (unsigned.status, unsigned.blocking_reason, unsigned.fallback_reason) == (SizingStatus.NOT_EVALUABLE, "SERVICE_LEVEL_UNSET", None)
    no_lead = size(ctx(lead_time_days=None))
    assert (no_lead.blocking_reason, no_lead.fallback_reason) == ("NOT_EVALUABLE_LEAD_TIME", None)
    assert unsigned.rop is None and no_lead.rop is None


def test_safety_stock_is_zero_and_max_is_never_below_rop():
    for series in (SMOOTH_12, [9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9]):
        result = size(ctx(series, std_monthly_qty=D(0) if len(set(series)) == 1 else None))
        assert result.safety_stock == 0 and result.max_stock >= result.rop
        assert result.trace["max_stock_floor"] == "ROP"


def test_max_above_twelve_months_of_own_usage_is_flagged_not_capped():
    result = size(ctx(), policy(ses_alpha_grid=(D("0.3"),), order_cycle_months=40))
    assert result.review_flags[0] == "MAX_ABOVE_12M_USAGE" and result.max_stock > 12 * 7.5


def test_a_sparse_critical_material_that_is_modelled_is_sized_without_a_review_flag():
    result = size(sba_ctx(criticality="CRITICAL", lead_time_days=D(120), sigma_lead_time_days=D(36)))
    assert result.model_type == "sba" and result.status is SizingStatus.SIZED and "CRITICALITY_REVIEW" not in result.review_flags


def test_the_registry_reaches_it_from_the_policy_and_it_is_deterministic():
    assert isinstance(sizer_for_policy(policy()), ModelSizer)
    assert size(ctx()) == size(ctx())


def test_it_does_not_read_donors():
    from tests.i7.test_oar_similarity import neighbour_with

    assert size(ctx(neighbours=(neighbour_with("0.9", 1, 99, 999),))) == size(ctx())
