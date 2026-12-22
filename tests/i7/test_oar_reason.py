"""The "Move from OAR to Min-Max ordering" reason and the "i" walkthrough: deterministic text from the row and its trace.

The worked example is DRIVE KEY 25": 19 uses in 12 months (eligible on usage), 32 issues over a 24-month history, demand about every 3
months, a 40-day lead time, an 85% service level and one large month (24 units in Aug 2025). Its figures were checked by hand:
Lm = 40 / 30.44 = 1.31 months; p = 24 / 8 = 3; lambda = 1.31 / 3 = 0.438; average size 98 / 8 = 12.25; expected usage 0.438 x 12.25 = 5.37;
chance of 0 / 1 demands 64.5% / 28.3% (92.8% together); Max = 15 + larger of (98 / 24 x 3 = 12.25 -> 13, 98 / 32 = 3.06 -> 4) = 28.
"""

import dataclasses
from datetime import date
from decimal import Decimal
from statistics import stdev
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.ai import AIError, Completion
from app.core.criticality import CriticalityTier
from app.initiatives.i7.contracts.recommendation import RecommendationFactor
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy
from app.initiatives.i7.recommendations import builder, oar_calculation, oar_reason, rationale, sizing_view
from app.initiatives.i7.recommendations.builder import BuiltRecommendation
from app.initiatives.i7.recommendations.types import (
    ConversionDecision,
    ConversionEligibility,
    ConversionTrigger,
    ExpectedImpact,
    ImpactStatus,
    LifecycleStatus,
)

D = Decimal
SIZES = {1: 12, 4: 12, 7: 10, 10: 10, 13: 24, 16: 8, 19: 10, 22: 12}   # months from Jul 2024; month 13 is Aug 2025
SERIES = tuple(D(SIZES.get(i, 0)) for i in range(24))


def policy(method="oar_statistic", level=0.85, **sizing) -> PolicyDocument:
    matrix = tuple((ServiceLevelKey(criticality=CriticalityTier(t), circuit=None), level)
                   for t in ("CRITICAL", "IMPACT", "INSURANCE", "NORMAL", "DORMANT", "CAPITAL"))
    sizing.setdefault("shadow", False)
    return PolicyDocument(service_level=ServiceLevelPolicy(matrix=matrix), oar_sizing=OarSizingPolicy(method=method, **sizing))


def drive_key_row(series=SERIES, **overrides) -> SimpleNamespace:
    values = [float(v) for v in series if v > 0]
    total = sum(series)
    base = dict(
        sap_material_number="5000012345", sap_plant_code="1300", history_status="SUFFICIENT", criticality="CRITICAL",
        non_zero_periods=len(values), consumption_count_12m=19, demand_class="INTERMITTENT", feature_run_id=11, oar_scope="IN_SCOPE",
        current_safety_stock=D(0), current_reorder_point=D(0), current_maximum_stock=D(0), unit_price=D(149068),
        lead_time_days=D(40), planned_delivery_time_days=40,
        oar_history_tier="RICH", oar_age_source="ASSUMED", oar_window_start=date(2024, 7, 1), oar_window_months=len(series),
        oar_demand_months=len(values), oar_issue_events=32, oar_total_qty=total, oar_mean_monthly_qty=total / len(series),
        oar_std_monthly_qty=D(str(stdev([float(v) for v in series]))), oar_mean_nonzero_qty=total / len(values),
        oar_std_nonzero_qty=D(str(stdev(values))), oar_adi=D(3), oar_cv_squared=D("0.16"), oar_demand_pattern="INTERMITTENT",
        oar_mean_issue_size=total / 32, oar_p75_issue_size=D(4), oar_max_issue_size=D(24), oar_issue_size_source="ISSUE_LINES",
        oar_lead_time_days=D(40), oar_lead_time_source="PLIFZ", oar_sigma_lead_time_days=D(12),
        oar_run_id=None, status=None, confidence=None, neighbour_count=None, best_similarity=None, estimate_status=None,
        oar_safety_stock=None, oar_rop=None, oar_max_stock=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def drive_key(pol=None, series=SERIES, **overrides) -> BuiltRecommendation:
    return builder.build_own_usage_recommendation(drive_key_row(series, **overrides), pol or policy(), series)


# --- the DRIVE KEY 25" example ---------------------------------------------------------------------------------------------------


DRIVE_KEY_REASON = (
    "This part is used often: 19 times in the last 12 months. A part needs more than 4 uses in that time to qualify. It is also marked Critical, which is a level that qualifies.\n"
    "We worked this out from its last 24 months of use: it was needed in 8 of those months (32 issues), about every 3 months, about 12 units "
    "at a time. Lead time is 40 days. One month was unusually large (24 units in Aug 2025). A reorder point of 15 should cover about 8.5 out "
    "of 10 cases while waiting for a delivery.\n"
    "The maximum of 28 is the reorder point plus about 3 months of normal usage (13 units), so it is not reordered too often.\n"
    "Please check whether the large month in Aug 2025 was a one-off: it is raising these numbers."
)


def test_drive_key_numbers_are_the_hand_checked_ones():
    built = drive_key()
    trace = oar_reason.trace_of(built)
    assert trace["path"] == "COMPOUND_POISSON_EXACT_TAIL"
    assert Decimal(trace["lead_time_months"]) == pytest.approx(Decimal("1.31406"), abs=Decimal("0.00001"))
    assert (trace["p_interval_months"], trace["order_cycle_term"], trace["issue_size_term"]) == ("3", "13", "4")
    assert Decimal(trace["lambda_lead_time"]) == pytest.approx(Decimal("0.43802"), abs=Decimal("0.00001"))
    assert Decimal(trace["expected_lead_time_demand"]) == pytest.approx(Decimal("5.3657"), abs=Decimal("0.0001"))
    assert (built.recommended_rop, built.recommended_max_stock) == (D(15), D(28))
    assert Decimal(trace["tail_probability"]) == pytest.approx(Decimal("0.8517"), abs=Decimal("0.0001"))
    assert trace["peak_month_qty"] == "24" and trace["peak_month"] == "2025-08" and trace["peak_month_unusual"] == "true"


def test_drive_key_reason_is_exactly_this_text():
    assert oar_reason.build_reason(drive_key()) == DRIVE_KEY_REASON


def test_the_row_ends_with_the_stock_value_it_ties_up():
    """The detail adds it when read (the price's currency is not known when the reason is written): 149,068 x (15 - 0) = 2,236,020."""
    assert oar_reason.tied_up_sentence(D(149068), D(0), D(15), "ZAR") == "Stock value tied up: R 2,236,020."
    assert oar_reason.tied_up_sentence(D(149068), D(15), D(10), "NAD") == "Stock value released: R 745,340."
    assert oar_reason.tied_up_sentence(D(149068), D(10), D(10), "ZAR") == "The stock value does not change."
    assert oar_reason.tied_up_sentence(D(149068), D(0), D(15), "USD") is None       # a currency the figure is not stated in
    assert oar_reason.tied_up_sentence(D(149068), D(0), D(15), None) is None
    assert oar_reason.tied_up_sentence(D("0.5"), D(0), D(15), "ZAR") is None        # a placeholder price
    assert oar_reason.tied_up_sentence(None, D(0), D(15), "ZAR") is None


def test_the_detail_puts_the_value_on_the_end_of_the_reason_for_a_sized_oar_row_only():
    from app.schemas.i7.recommendations import _with_value_tied_up

    row = SimpleNamespace(rationale_text=DRIVE_KEY_REASON, is_oar=True, recommended_rop=D(15), unit_price=D(149068), current_rop=D(0))
    assert _with_value_tied_up(row, "ZAR").endswith("\nStock value tied up: R 2,236,020.")
    assert _with_value_tied_up(row, None) == DRIVE_KEY_REASON
    assert _with_value_tied_up(SimpleNamespace(**{**row.__dict__, "is_oar": False}), "ZAR") == DRIVE_KEY_REASON
    assert _with_value_tied_up(SimpleNamespace(**{**row.__dict__, "recommended_rop": None}), "ZAR") == DRIVE_KEY_REASON
    assert _with_value_tied_up(SimpleNamespace(**{**row.__dict__, "rationale_text": None}), "ZAR") is None


# --- plain language, whatever the method ---------------------------------------------------------------------------------------


def _paths():
    smooth = tuple(D(v) for v in (8, 10, 9, 11, 10, 9, 12, 10, 9, 11, 10, 8) * 2)
    return {
        "exact tail": dict(),
        "compound Poisson": dict(lead_time_days=D(120), oar_lead_time_days=D(120), planned_delivery_time_days=120, oar_sigma_lead_time_days=D(36)),
        "normal approximation": dict(series=smooth, oar_demand_pattern="SMOOTH", oar_demand_months=24, oar_issue_events=24,
                                     oar_mean_nonzero_qty=D(10), oar_std_nonzero_qty=D(1), oar_std_monthly_qty=D(1)),
    }


@pytest.mark.parametrize("name", list(_paths()))
def test_an_own_usage_reason_is_plain_and_never_mentions_similar_materials(name):
    options = dict(_paths()[name])
    series = options.pop("series", SERIES)
    text = oar_reason.build_reason(drive_key(series=series, **options))
    lowered = text.lower()
    assert "similar" not in lowered and "safety" not in lowered
    assert not any(word in lowered for word in oar_reason.TECHNICAL_WORDS), text
    assert len(text.split("\n")) in (3, 4)          # a part for why it can move, the reorder point, the maximum, and (only if relevant) what to check


def test_the_model_paths_are_plain_too():
    for model in ("ses", "sba"):
        pol = policy("oar_model", model_type=model, exact_tail_below_events=0.1)
        built = drive_key(pol, lead_time_days=D(120), oar_lead_time_days=D(120), planned_delivery_time_days=120, oar_sigma_lead_time_days=D(36))
        text = oar_reason.build_reason(built)
        assert built.sizing_model_type == model
        assert "simple forecast" in text and "similar" not in text.lower()
        assert not any(word in text.lower() for word in oar_reason.TECHNICAL_WORDS), text


def test_why_it_can_move_names_the_real_trigger():
    def part_one(**conversion):
        base = dict(eligibility=ConversionEligibility.ELIGIBLE, trigger=ConversionTrigger.CONSUMPTION_FREQUENCY, consumption_count_12m=19,
                    consumption_count_threshold=4, production_impact=False, detail="d", consumption_count_months=12)
        base.update(conversion)
        built = drive_key()
        return oar_reason._part_why_it_can_move(dataclasses.replace(built, conversion=ConversionDecision(**base)))

    assert part_one() == (
        "This part is used often: 19 times in the last 12 months. A part needs more than 4 uses in that time to qualify. "
        "It is also marked Critical, which is a level that qualifies."
    )
    both = part_one(trigger=ConversionTrigger.CONSUMPTION_AND_CRITICALITY)
    assert both.startswith("This part is used often: 19 times") and both.endswith("which is a level that qualifies.")
    too_little = part_one(eligibility=ConversionEligibility.NOT_ELIGIBLE, trigger=ConversionTrigger.NONE, consumption_count_12m=2, production_impact=True)
    assert too_little.startswith("This part does not qualify for Min-Max ordering at the moment: it needs both enough use and a qualifying criticality level")
    assert "used only 2 times in the last 12 months (more than 4 are needed)" in too_little
    wrong_tier = part_one(eligibility=ConversionEligibility.NOT_ELIGIBLE, trigger=ConversionTrigger.NONE, production_impact=False)
    assert "which is not a level that qualifies, even though it was used 19 times" in wrong_tier


def test_the_maximum_says_one_usual_order_when_that_is_what_set_it():
    big = drive_key(oar_mean_issue_size=D(30), oar_max_issue_size=D(30))
    assert "the reorder point plus one usual order (30 units)" in oar_reason.build_reason(big)


def test_what_to_check_appears_only_when_something_calls_for_it():
    quiet = drive_key(series=tuple(D(v) for v in (0, 10, 0, 0, 10, 0, 0, 10, 0, 0, 10, 0) * 2))
    assert len(oar_reason.build_reason(quiet).split("\n")) == 3
    flagged = drive_key(policy(max_cover_flag_months=1))
    last = oar_reason.build_reason(flagged).split("\n")[-1]
    assert "The maximum is more than a year of this part's normal usage." in last


def test_a_forecast_far_from_the_plain_calculation_says_so_in_plain_words():
    built = drive_key()
    flagged = dataclasses.replace(built, sizing_review_flags=("MODEL_DIVERGES_FROM_STATISTIC",),
                                  calculation_trace=built.calculation_trace + (("statistic_rop", "40"),))
    assert "far from a plain calculation from its use (a plain calculation from its use gives 40): worth a second look." in oar_reason.build_reason(flagged)


# --- similar materials: only for the similarity method ------------------------------------------------------------------------


def similarity_built(**overrides) -> BuiltRecommendation:
    defaults = dict(
        sap_material_number="5000019221", sap_plant_code="1300", status=LifecycleStatus.READY_FOR_REVIEW, is_oar=True, demand_class="UNCLASSIFIED",
        history_status="COLD_START", criticality="CRITICAL", current_safety_stock=None, current_rop=D(0), current_max_stock=D(0),
        recommended_safety_stock=None, recommended_rop=D(10), recommended_max_stock=D(14), baseline_model=None, forecast_rate=None,
        lead_time_method=None, safety_stock_method=None, max_stock_strategy=None, confidence="MEDIUM", oar_neighbour_count=3,
        oar_best_similarity=D("0.869118"), circuit=None, unit_price=D(149068), lead_time_days=D(56), lead_time_variance_days=D(0),
        service_level=D("0.98"), z_factor=D("2.05"),
        conversion=ConversionDecision(ConversionEligibility.ELIGIBLE, ConversionTrigger.CONSUMPTION_AND_CRITICALITY, 7, 4, True, "d", 12),
        blocking_reason=None, factors=(RecommendationFactor(label="OAR", detail="x"),), calculation_trace=(), impact=ExpectedImpact(status=ImpactStatus.AVAILABLE),
        feature_run_id=1, forecast_run_id=None, inventory_run_id=None, oar_run_id=7, policy_id="p", policy_version=1,
    )
    defaults.update(overrides)
    return BuiltRecommendation(**defaults)


def test_a_similarity_row_says_it_came_from_similar_materials():
    text = oar_reason.build_reason(similarity_built())
    assert text.split("\n")[1] == (
        "Its own history is too short to work out a reorder point, so the reorder point of 10 is taken from 3 similar materials, "
        "the closest matching 87%. Lead time is 56 days."
    )
    assert "The maximum of 14 is taken from the same similar materials." in text
    assert "Confidence in this estimate is medium" in text


def test_the_reason_never_names_similar_materials_unless_the_method_is_similarity():
    """The bug: an own-usage row said its values came from similar materials. Whatever the method, the text and the model's instructions follow it."""
    own = drive_key()
    assert "similar" not in oar_reason.build_reason(own).lower()
    assert "Do NOT mention similar materials" in rationale._oar_context(own)["similarity_rule"]
    assert "you may say so" in rationale._oar_context(similarity_built())["similarity_rule"]


# --- the AI may only smooth the wording ----------------------------------------------------------------------------------------


def _completion(text, provider="foundry"):
    return Completion(text=text, model="gpt-x", provider=provider)


def _generate(built, reply):
    with patch("app.initiatives.i7.recommendations.rationale.complete_with_prompt", return_value=reply if not isinstance(reply, Exception) else None,
               side_effect=reply if isinstance(reply, Exception) else None):
        return rationale.generate_rationale(built)


def test_a_polish_that_adds_nothing_replaces_the_template_and_is_labelled_ai():
    built = drive_key()
    polished = DRIVE_KEY_REASON.replace("This part is used often:", "This part gets used a lot:")
    result = _generate(built, _completion(polished))
    assert (result.text, result.source) == (polished, rationale.RATIONALE_SOURCE_AI)


@pytest.mark.parametrize("bad", [
    DRIVE_KEY_REASON + " It should cost about 7 million.",                       # a new number
    DRIVE_KEY_REASON.replace("15", "16"),                                         # a changed number
    DRIVE_KEY_REASON + " This uses a Poisson distribution.",                      # a technical word
    DRIVE_KEY_REASON + " Similar materials agree.",                               # similar materials on an own-usage row
])
def test_a_polish_that_adds_a_fact_a_number_or_a_technical_word_is_refused_and_the_template_stands(bad):
    result = _generate(drive_key(), _completion(bad))
    assert (result.text, result.source) == (DRIVE_KEY_REASON, rationale.RATIONALE_SOURCE_FALLBACK)


def test_the_template_stands_when_the_model_is_unavailable_or_is_the_stub():
    for reply in (AIError("down"), _completion("anything 99", provider="stub"), _completion("   ")):
        result = _generate(drive_key(), reply)
        assert (result.text, result.source) == (DRIVE_KEY_REASON, rationale.RATIONALE_SOURCE_FALLBACK)


def test_the_guard_by_hand():
    draft = "Reorder at 15. Lead time is 40 days (1,200 units)."
    assert oar_reason.smoothing_is_safe(draft, "Please reorder when stock reaches 15; the lead time is 40 days (1200 units).", "oar_statistic")
    assert not oar_reason.smoothing_is_safe(draft, "Reorder at 15 or 20.", "oar_statistic")
    assert oar_reason.smoothing_is_safe(draft, "Taken from similar materials: reorder at 15.", "similarity")
    assert not oar_reason.smoothing_is_safe(draft, "Taken from similar materials: reorder at 15.", "oar_model")


# --- the step-by-step walkthrough ----------------------------------------------------------------------------------------------


def _row(built):
    return SimpleNamespace(is_oar=True, recommended_rop=built.recommended_rop, recommended_max_stock=built.recommended_max_stock,
                           sizing_method_used=built.sizing_method_used, sizing_model_type=built.sizing_model_type,
                           oar_neighbour_count=built.oar_neighbour_count, oar_best_similarity=built.oar_best_similarity)


def steps_of(built):
    return {s["title"]: s for s in oar_calculation.calculation(_row(built), oar_reason.trace_of(built))["steps"]}


def test_the_exact_tail_walkthrough_matches_the_hand_calculation():
    steps = steps_of(drive_key())
    assert list(steps) == [
        "Lead time in months", "Average gap between demand months", "Expected demands while waiting", "Expected usage while waiting",
        "Smallest stock that covers 85% of cases", "Why not the quick formula", "Reorder point", "Maximum stock", "Buffer inside the reorder point",
        "Largest month",
    ]
    assert (steps["Lead time in months"]["numbers"], steps["Lead time in months"]["result"]) == ("40 ÷ 30.44", "Lₘ = 1.31 months")
    assert (steps["Average gap between demand months"]["numbers"], steps["Average gap between demand months"]["result"]) == ("24 ÷ 8", "p = 3 months")
    assert (steps["Expected demands while waiting"]["numbers"], steps["Expected demands while waiting"]["result"]) == ("1.31 ÷ 3", "λ = 0.44")
    assert (steps["Expected usage while waiting"]["numbers"], steps["Expected usage while waiting"]["result"]) == ("0.44 × 12.25", "5.37 units")
    cover = steps["Smallest stock that covers 85% of cases"]
    assert cover["result"] == "15 units (it covers 85.17% of cases)"
    assert cover["table"] == {"headers": ["Demands while waiting", "Chance", "Adds up to"],
                              "rows": [["0", "64.5%", "64.5%"], ["1", "28.3%", "92.8%"], ["2", "6.2%", "99.0%"]]}
    assert steps["Why not the quick formula"]["note"] == "Fewer than 1 demand is expected while waiting, so the normal formula (which gave 15) is not reliable."
    assert steps["Reorder point"]["result"] == "ROP = 15"
    assert (steps["Maximum stock"]["numbers"], steps["Maximum stock"]["result"]) == ("15 + larger of (13, 4) = 15 + 13", "Max = 28")
    assert (steps["Buffer inside the reorder point"]["numbers"], steps["Buffer inside the reorder point"]["result"]) == (
        "15 − 5.37", "9.63 units. There is no separate safety stock.")


def test_the_walkthrough_ends_with_the_big_month_and_keeps_the_raw_trace_for_technical_details():
    built = drive_key()
    walk = oar_calculation.calculation(_row(built), oar_reason.trace_of(built))
    assert walk["steps"][-1] == {"title": "Largest month", "formula": None, "numbers": None, "result": None,
                                 "note": "One month was unusually large: 24 units in Aug 2025.", "table": None}
    technical = {item["label"]: item["value"] for item in walk["technical"]}
    assert technical["path"] == "COMPOUND_POISSON_EXACT_TAIL" and technical["tail_quantile"] == "15" and technical["peak_month"] == "2025-08"


def test_the_compound_walkthrough_shows_the_cover_with_its_numbers():
    built = drive_key(**_paths()["compound Poisson"])
    trace = oar_reason.trace_of(built)
    assert trace["path"] == "COMPOUND_POISSON"
    steps = steps_of(built)
    cover = steps["Cover for variability"]
    assert cover["formula"] == "cover = z × √(λ × (σ² + μ²))" and cover["numbers"].startswith("1.04 × √(")
    assert cover["result"] == f"{oar_calculation.f2(trace['variability_cover'])} units" and cover["note"] == "z = 1.04 comes from the 85% service level."
    assert steps["Reorder point"]["formula"] == "ROP = round up (expected usage + cover)"
    assert "Why not the quick formula" not in steps


def test_the_normal_walkthrough():
    options = dict(_paths()["normal approximation"])
    series = options.pop("series")
    built = drive_key(series=series, **options)
    trace = oar_reason.trace_of(built)
    assert trace["path"] == "NORMAL_APPROXIMATION"
    steps = steps_of(built)
    assert steps["Usual monthly usage and how much it varies"]["result"].startswith("D = 9.75 units")
    assert steps["Cover for variability"]["formula"] == "cover = z × √(Lₘ × σ² + D² × σL²)"
    assert steps["Reorder point"]["result"] == f"ROP = {int(built.recommended_rop)}"


@pytest.mark.parametrize("model", ["ses", "sba"])
def test_the_model_walkthrough_names_the_model(model):
    built = drive_key(policy("oar_model", model_type=model, exact_tail_below_events=0.1),
                      lead_time_days=D(120), oar_lead_time_days=D(120), planned_delivery_time_days=120, oar_sigma_lead_time_days=D(36))
    steps = steps_of(built)
    forecast = next(s for t, s in steps.items() if t.startswith("Expected monthly usage ("))
    assert forecast["title"] == f"Expected monthly usage ({model.upper()})" and forecast["result"].endswith("units a month")
    assert steps["Cover for variability"]["formula"] == "cover = z × √(Lₘ × σe² + F² × σL²)"


def test_the_lightgbm_walkthrough_lists_the_drivers():
    trace = {"path": "LIGHTGBM_QUANTILE", "service_level": "0.85", "z_factor": "1.04", "lead_time_days": "60", "lead_time_months": "1.97",
             "horizon_months": "2", "forecast_monthly": "4.1", "lightgbm_quantile_raw": "9.3", "expected_lead_time_demand": "8.08",
             "variability_cover": "1.22", "lightgbm_contrib_1": "months_since_last_demand:+3.1000", "lightgbm_contrib_2": "rolling_12_sum:-1.2000",
             "order_cycle_months": "3", "order_cycle_term": "13", "issue_size_term": "4"}
    row = SimpleNamespace(is_oar=True, recommended_rop=D(10), recommended_max_stock=D(23), sizing_method_used="oar_model", sizing_model_type="lightgbm")
    steps = {s["title"]: s for s in oar_calculation.calculation(row, trace)["steps"]}
    assert steps["Period looked at"]["result"] == "2 months"
    assert steps["What moved the model's answer most"]["table"]["rows"] == [["1", "months since last demand", "+3.1000"], ["2", "rolling 12 sum", "-1.2000"]]
    assert steps["Reorder point"]["numbers"] == "round up (9.30)" and steps["Reorder point"]["result"] == "ROP = 10"


def test_the_similarity_walkthrough_and_rows_with_nothing_to_explain():
    built = similarity_built()
    steps = steps_of(built)
    assert steps["Similar materials found"]["result"] == "3 similar materials, closest match 87%"
    assert (steps["Reorder point"]["result"], steps["Maximum stock"]["result"]) == ("ROP = 10", "Max = 14")
    stock_item = SimpleNamespace(is_oar=False, recommended_rop=D(5), sizing_method_used=None)
    no_value = SimpleNamespace(is_oar=True, recommended_rop=None, sizing_method_used="oar_statistic")
    assert oar_calculation.calculation(stock_item, {}) is None and oar_calculation.calculation(no_value, {}) is None


def test_the_detail_block_carries_the_walkthrough_and_the_history_window():
    built = drive_key()
    row = SimpleNamespace(
        is_oar=True, calculation_trace=";".join(f"{k}={v}" for k, v in built.calculation_trace), sizing_method_used="oar_statistic",
        sizing_method_requested="oar_statistic", sizing_model_type=None, sizing_model_version=None, sizing_fallback_reason=None,
        sizing_history_tier="RICH", sizing_demand_pattern="INTERMITTENT", sizing_lead_time_source="PLIFZ", sizing_review_flags=None,
        recommended_rop=built.recommended_rop, recommended_max_stock=built.recommended_max_stock, lead_time_days=D(40),
        oar_neighbour_count=None, oar_best_similarity=None,
    )
    info = sizing_view.sizing_info(row)
    assert info["history_months"] == 24 and info["calculation"]["steps"][0]["title"] == "Lead time in months"
    assert any(item["label"] == "path" for item in info["calculation"]["technical"])
    old = SimpleNamespace(**{**row.__dict__, "sizing_method_used": None, "calculation_trace": None})
    assert sizing_view.sizing_info(old)["history_months"] is None


# --- no safety stock on an OAR row ---------------------------------------------------------------------------------------------


def test_the_oar_excel_export_has_no_safety_stock_column_and_the_reason_never_says_safety_stock():
    from app.initiatives.i7.reporting import recommendations_export as export

    assert not [c for c in export.OAR_COLUMNS if "safety" in c.lower() or c.upper().endswith(" SS")]
    for built in (drive_key(), similarity_built()):
        assert "safety" not in oar_reason.build_reason(built).lower()
        assert built.recommended_safety_stock in (None, D(0))


def test_an_adjust_on_an_oar_row_cannot_set_a_safety_stock():
    from app.api.i7.approvals import adjusted_values
    from app.initiatives.i7.recommendations.types import ApprovalAction

    def body(**over):
        base = dict(action=ApprovalAction.ADJUST, new_rop=5, new_max_stock=9, new_safety_stock=3)
        base.update(over)
        return SimpleNamespace(**base)

    assert adjusted_values(body(), SimpleNamespace(is_oar=True)).safety_stock is None          # an OAR row: not applied
    assert adjusted_values(body(), SimpleNamespace(is_oar=False)).safety_stock == 3            # a stock item: as before
    assert adjusted_values(body(), SimpleNamespace(is_oar=True)).rop == 5
    assert adjusted_values(body(action=ApprovalAction.APPROVE), SimpleNamespace(is_oar=False)) is None
    assert adjusted_values(body(new_rop=None), SimpleNamespace(is_oar=False)) is None
