"""``recommendations/sizing_view``: the stored trace and columns read back as the detail card's sizing block."""

from types import SimpleNamespace

from app.initiatives.i7.recommendations import sizing_view as view


def row(**o):
    base = dict(
        is_oar=True, sizing_method_used="oar_statistic", sizing_method_requested="oar_statistic", sizing_model_type=None,
        sizing_model_version=None, sizing_fallback_reason=None, sizing_history_tier="RICH", sizing_demand_pattern="SMOOTH",
        sizing_lead_time_source="PLIFZ", sizing_review_flags=None, recommended_rop=5, lead_time_days=31, calculation_trace=None,
    )
    base.update(o)
    return SimpleNamespace(**base)


def test_the_trace_parses_on_the_first_equals_and_the_last_repeat_wins():
    assert view.parse_trace("a=1;b=x=y;;c;a=2;=z") == {"a": "2", "b": "x=y"}
    assert view.parse_trace(None) == {} and view.parse_trace("") == {}


def test_a_stock_item_has_no_block():
    assert view.sizing_info(row(is_oar=False)) is None


def test_the_reason_by_method():
    trace = "usage_issue_events=7;usage_window_months=24;usage_demand_months=6;service_level=0.98;forecast_monthly=0.4"
    stat = view.sizing_info(row(sizing_demand_pattern="INTERMITTENT", calculation_trace=trace))
    assert stat["reason"] == "Based on this material's own usage: 7 issues over 24 months (intermittent), 31-day lead time, 98% service level."
    sba = view.sizing_info(row(sizing_method_used="oar_model", sizing_model_type="sba", calculation_trace=trace))
    assert sba["reason"] == "Forecast about 0.4 units a month (SBA, from 6 demand months over 24). The reorder point covers 98% of lead-time demand."
    ses = view.sizing_info(row(sizing_method_used="oar_model", sizing_model_type="ses", calculation_trace=trace))
    assert "(SES, from 24 months of usage)" in ses["reason"]
    assert view.sizing_info(row(sizing_method_used="similarity"))["reason"] is None
    assert view.sizing_info(row(sizing_method_used=None))["reason"] is None  # an old row: similarity's own wording stays


def test_no_values_means_no_reason():
    assert view.sizing_info(row(recommended_rop=None))["reason"] is None


def test_a_fallback_is_named_in_the_reason_and_the_chain_is_split():
    info = view.sizing_info(row(sizing_fallback_reason="LIGHTGBM_NOT_AVAILABLE;SES_NEEDS_12_MONTHS", calculation_trace="usage_issue_events=3;usage_window_months=6"))
    assert info["fallback_chain"] == ["LIGHTGBM_NOT_AVAILABLE", "SES_NEEDS_12_MONTHS"]
    assert "A simpler method answered (LIGHTGBM_NOT_AVAILABLE, SES_NEEDS_12_MONTHS)" in info["reason"]


def test_shadow_entries_and_key_values_and_no_donor_reference():
    trace = ("shadow_oar_model=ERROR:RuntimeError;shadow_oar_statistic_status=NOT_EVALUABLE;shadow_oar_statistic_blocked=SERVICE_LEVEL_UNSET;"
             "shadow_similarity_status=SUCCESS;shadow_similarity_rop=12;path=NORMAL_APPROXIMATION;"
             "variability_cover=5.44")
    info = view.sizing_info(row(calculation_trace=trace))
    shadow = {s["method"]: s for s in info["shadow"]}
    assert shadow["oar_model"]["note"] == "ERROR:RuntimeError" and shadow["oar_statistic"]["note"] == "SERVICE_LEVEL_UNSET"
    assert shadow["similarity"]["rop"] == 12.0 and shadow["similarity"]["max_stock"] is None
    assert "donor_reference" not in info
    assert [kv["label"] for kv in info["key_values"]] == ["Calculation", "Variability cover (inside the ROP)"]
    assert info["show_donors"] is False


def test_flags_come_from_the_stored_column_and_there_is_no_review_block():
    info = view.sizing_info(row(sizing_review_flags="MAX_ABOVE_12M_USAGE;MODEL_DIVERGES_FROM_STATISTIC"))
    assert info["review_flags"] == ["MAX_ABOVE_12M_USAGE", "MODEL_DIVERGES_FROM_STATISTIC"]
    assert not {"criticality_review", "action", "values_source", "insurance_min_rop"} & set(info)


def test_a_lightgbm_row_names_the_model_its_version_and_what_moved_it_most():
    trace = ("service_level=0.95;forecast_monthly=9.9;lightgbm_model_version=oar-lgbm-1;lightgbm_quantile_raw=21.4;horizon_months=2;"
             "lightgbm_contrib_1=months_since_last_demand:+3.1000;lightgbm_contrib_2=rolling_12_sum:-1.2000;lightgbm_contrib_3=log10_price:+0.4000;"
             "lightgbm_contrib_4=month:+0.1000")
    info = view.sizing_info(row(sizing_method_used="oar_model", sizing_model_type="lightgbm", sizing_model_version="oar-lgbm-1", calculation_trace=trace))
    assert info["reason"] == (
        "Forecast about 9.9 units a month (LightGBM, a model trained across many materials, oar-lgbm-1). "
        "The reorder point covers 95% of lead-time demand. What moved it most: months since last demand, rolling 12 sum, log10 price."
    )
    assert info["model_type"] == "lightgbm" and info["model_version"] == "oar-lgbm-1"
    shown = {kv["label"]: kv["value"] for kv in info["key_values"]}
    assert shown["Model version"] == "oar-lgbm-1" and shown["Modelled lead-time demand covered"] == "21.4" and shown["Lead-time horizon (months)"] == "2"
    assert shown["Main driver 1 (feature: effect on the ROP)"] == "months_since_last_demand:+3.1000" and "Main driver 4" not in shown
