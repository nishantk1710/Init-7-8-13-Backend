"""The OAR sizing settings: the switch, its flags and the policy values behind it (Phase 1: held, not yet read by a sizer)."""

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.initiatives.i7.errors import ConfigurationError
from app.initiatives.i7.features.builder import apply_history_window
from app.initiatives.i7.policy import OarSizingPolicy, PolicyDocument
from app.initiatives.i7.policy.dev_fixtures import default_policy, oar_sizing_policy

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def test_defaults_are_the_specified_ones():
    p = OarSizingPolicy()
    assert (p.method, p.model_type, p.shadow) == ("similarity", "auto", True)
    assert (p.lightgbm_enabled, p.donor_fallback_enabled) == (False, False)
    assert (p.own_history_months, p.order_cycle_months) == (24, 3)
    assert (p.insurance_min_rop, p.insurance_min_max) == (0, 1)
    assert p.lead_time_default_days is None
    assert (p.ses_min_effective_months, p.sba_min_demand_months, p.min_error_points) == (12, 2, 6)
    assert p.model_diverge_ratio == 3.0 and p.max_cover_flag_months == 12


def test_merging_changes_nothing_the_default_method_is_similarity_everywhere():
    assert OarSizingPolicy().method == "similarity"
    assert Settings(_env_file=None).i7_oar_sizing_method == "similarity"
    assert default_policy().oar_sizing.method == "similarity"
    assert PolicyDocument().oar_sizing.method == "similarity"


def test_the_example_env_does_not_switch_the_method_on():
    lines = ENV_EXAMPLE.read_text().splitlines()
    assert "# I7_OAR_SIZING_METHOD=oar_statistic" in lines
    assert not [line for line in lines if line.startswith("I7_OAR_SIZING_METHOD")]


def test_the_shared_creation_date_threshold_is_a_policy_value():
    assert OarSizingPolicy().ersda_shared_date_threshold == 100
    with pytest.raises(ValidationError):
        OarSizingPolicy(ersda_shared_date_threshold=1)


def test_by_default_inventory_controller_and_engineering_head_may_decide_a_criticality_review():
    assert OarSizingPolicy().criticality_review_roles == ("Inventory Controller", "Engineering Head")
    assert oar_sizing_policy(Settings(_env_file=None)).criticality_review_roles == ("Inventory Controller", "Engineering Head")
    assert oar_sizing_policy(Settings(_env_file=None, i7_oar_criticality_review_roles=" Plant Head , Commercial Head ")).criticality_review_roles == ("Plant Head", "Commercial Head")


def test_the_alpha_grids_are_the_existing_ones():
    from app.initiatives.i7.forecasting import ses, sba

    p = OarSizingPolicy()
    assert p.ses_alpha_grid == ses.ALPHA_GRID
    assert p.sba_alpha_grid == sba.ALPHA_GRID
    assert p.ses_alpha_grid[-1] == Decimal("0.95") and p.sba_alpha_grid[-1] == Decimal("0.20")


@pytest.mark.parametrize("field,value", [("method", "donors"), ("model_type", "arima")])
def test_an_unknown_switch_value_is_refused(field, value):
    with pytest.raises(ValidationError):
        OarSizingPolicy(**{field: value})


def test_the_insurance_maximum_cannot_be_below_its_reorder_point():
    with pytest.raises(ValidationError):
        OarSizingPolicy(insurance_min_rop=2, insurance_min_max=1)


def test_the_policy_is_part_of_the_document_and_frozen():
    doc = PolicyDocument()
    assert isinstance(doc.oar_sizing, OarSizingPolicy)
    with pytest.raises(ValidationError):
        doc.oar_sizing.method = "similarity"


def test_the_sizing_window_must_equal_the_demand_window():
    doc = PolicyDocument(oar_sizing=OarSizingPolicy(own_history_months=12, issue_line_history_months=30))
    with pytest.raises(ConfigurationError, match="must equal the demand window"):
        doc.validate_document()
    PolicyDocument().validate_document()


def test_the_history_window_setting_moves_both_windows_together():
    policy = apply_history_window(PolicyDocument(), 12)
    policy.validate_document()
    assert policy.oar_sizing.own_history_months == policy.consumption_window.window_months == 12
    assert policy.oar_sizing.issue_line_history_months >= 12


def test_settings_reach_the_policy():
    settings = Settings(
        _env_file=None,
        i7_oar_sizing_method="oar_model",
        i7_oar_model_type="sba",
        i7_oar_sizing_shadow=False,
        i7_oar_lightgbm_enabled=True,
        i7_oar_donor_fallback_enabled=True,
        i7_oar_order_cycle_months=4,
        i7_oar_insurance_min_rop=1,
        i7_oar_insurance_min_max=2,
        i7_oar_lead_time_default_days=45,
    )
    p = oar_sizing_policy(settings)
    assert (p.method, p.model_type, p.shadow) == ("oar_model", "sba", False)
    assert (p.lightgbm_enabled, p.donor_fallback_enabled) == (True, True)
    assert (p.order_cycle_months, p.insurance_min_rop, p.insurance_min_max, p.lead_time_default_days) == (4, 1, 2, 45)


def test_settings_read_the_environment(monkeypatch):
    monkeypatch.setenv("I7_OAR_SIZING_METHOD", "similarity")
    monkeypatch.setenv("I7_OAR_MODEL_TYPE", "ses")
    monkeypatch.setenv("I7_OAR_SIZING_SHADOW", "false")
    settings = Settings(_env_file=None)
    assert (settings.i7_oar_sizing_method, settings.i7_oar_model_type, settings.i7_oar_sizing_shadow) == (
        "similarity", "ses", False,
    )
    monkeypatch.setenv("I7_OAR_SIZING_METHOD", "bogus")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_a_zero_lead_time_default_is_no_default():
    assert oar_sizing_policy(Settings(_env_file=None, i7_oar_lead_time_default_days=0)).lead_time_default_days is None


def test_the_deployed_policy_carries_the_sizing_policy(monkeypatch):
    monkeypatch.setenv("I7_OAR_SIZING_METHOD", "oar_model")
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        assert default_policy().oar_sizing.method == "oar_model"
    finally:
        get_settings.cache_clear()


def test_safety_stock_stays_off_for_oar():
    assert Settings(_env_file=None).i7_oar_safety_stock_enabled is False
    assert default_policy().safety_stock.oar_enabled is False


def test_every_new_setting_is_documented_in_env_example():
    text = ENV_EXAMPLE.read_text()
    for name in (
        "I7_OAR_SIZING_METHOD", "I7_OAR_MODEL_TYPE", "I7_OAR_SIZING_SHADOW", "I7_OAR_LIGHTGBM_ENABLED",
        "I7_OAR_LIGHTGBM_RETRAIN", "I7_OAR_DONOR_FALLBACK_ENABLED", "I7_OAR_ORDER_CYCLE_MONTHS",
        "I7_OAR_INSURANCE_MIN_ROP", "I7_OAR_INSURANCE_MIN_MAX", "I7_OAR_LEAD_TIME_DEFAULT_DAYS", "I7_OAR_CRITICALITY_REVIEW_ROLES",
    ):
        assert name in text, name
    # an empty value would not parse (an int setting), so the optional one must not be left active and empty
    assert "\nI7_OAR_LEAD_TIME_DEFAULT_DAYS=\n" not in text
