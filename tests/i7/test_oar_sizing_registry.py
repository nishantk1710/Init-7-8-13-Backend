"""The sizer registry and the shape of a sizing result."""

from dataclasses import FrozenInstanceError
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.initiatives.i7.oar.sizing import (
    MaterialContext,
    ModelSizer,
    OarSizer,
    SimilaritySizer,
    SizerNotAvailable,
    SizingResult,
    SizingStatus,
    StatisticSizer,
    UnknownSizingMethod,
    registered_methods,
    sizer_for,
    sizer_for_policy,
)
from app.initiatives.i7.oar.sizing import registry
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy


def test_the_sizers_that_exist_are_registered():
    assert registered_methods() == ("similarity", "oar_statistic", "oar_model")
    assert isinstance(sizer_for("similarity"), SimilaritySizer)
    assert isinstance(sizer_for("oar_statistic"), StatisticSizer)
    assert isinstance(sizer_for("oar_model"), ModelSizer)
    assert all(isinstance(sizer_for(m), OarSizer) for m in registered_methods())


def test_the_policy_picks_the_sizer():
    for method, cls in (("similarity", SimilaritySizer), ("oar_statistic", StatisticSizer), ("oar_model", ModelSizer)):
        policy = PolicyDocument(oar_sizing=OarSizingPolicy(method=method))
        assert type(sizer_for_policy(policy)) is cls


def test_a_method_with_no_sizer_is_refused_loudly_and_never_answered_by_another_method(monkeypatch):
    monkeypatch.delitem(registry._SIZERS, "oar_model")
    with pytest.raises(SizerNotAvailable, match="oar_model"):
        sizer_for("oar_model")
    with pytest.raises(SizerNotAvailable):
        sizer_for_policy(PolicyDocument(oar_sizing=OarSizingPolicy(method="oar_model")))
    assert registered_methods() == ("similarity", "oar_statistic")


def test_a_method_the_policy_does_not_allow_is_an_error():
    with pytest.raises(UnknownSizingMethod):
        sizer_for("donors")


def test_registering_under_an_unknown_name_or_twice_is_refused():
    class Other(OarSizer):
        def size(self, context, policy):  # pragma: no cover
            raise AssertionError

    with pytest.raises(UnknownSizingMethod):
        registry.register("donors")(Other)
    with pytest.raises(ValueError, match="already registered"):
        registry.register("similarity")(Other)
    assert registered_methods() == ("similarity", "oar_statistic", "oar_model")  # a refused registration changed nothing


def test_a_sizer_cannot_be_built_without_a_size_method():
    with pytest.raises(TypeError):
        OarSizer()  # type: ignore[abstract]


def test_the_result_is_immutable_and_reports_whether_it_sized():
    result = SizingResult(status=SizingStatus.SIZED, method_requested="oar_statistic", method_used="oar_statistic", rop=2, max_stock=3)
    assert result.is_sized
    with pytest.raises(FrozenInstanceError):
        result.rop = 5  # type: ignore[misc]
    assert not SizingResult(SizingStatus.NOT_EVALUABLE, "a", "a").is_sized
    assert not SizingResult(SizingStatus.CRITICALITY_REVIEW, "a", "a").is_sized


def test_a_context_is_built_from_a_feature_row():
    row = SimpleNamespace(
        sap_material_number="M1", sap_plant_code="1300", criticality="CRITICAL", history_status="COLD_START",
        oar_history_tier="SPARSE", oar_age_source="ERSDA", oar_window_start=date(2026, 1, 1), oar_window_months=7,
        oar_demand_months=2, oar_issue_events=2, oar_total_qty=Decimal(2), oar_mean_monthly_qty=Decimal("0.28"),
        oar_std_monthly_qty=None, oar_mean_nonzero_qty=Decimal(1), oar_std_nonzero_qty=Decimal(0), oar_adi=Decimal("3.5"),
        oar_cv_squared=Decimal(0), oar_demand_pattern="INTERMITTENT", oar_mean_issue_size=Decimal(1),
        oar_p75_issue_size=None, oar_max_issue_size=None, oar_issue_size_source="MONTHLY_AVERAGE",
        oar_lead_time_days=Decimal(31), oar_lead_time_source="PLIFZ", oar_sigma_lead_time_days=Decimal("9.3"),
    )
    context = MaterialContext.from_feature(row)
    assert (context.material, context.plant, context.criticality, context.history_tier) == ("M1", "1300", "CRITICAL", "SPARSE")
    assert (context.window_months, context.demand_months, context.lead_time_days) == (7, 2, Decimal(31))
    assert context.neighbours == () and context.monthly_qty is None


def test_a_context_from_a_row_without_the_oar_columns_is_all_none():
    context = MaterialContext.from_feature(SimpleNamespace(sap_material_number="M1", sap_plant_code="1300"))
    assert context.history_tier is None and context.lead_time_days is None and context.criticality is None


def test_every_feature_column_reaches_the_context():
    from app.initiatives.i7.features.oar_window import OAR_COLUMNS

    row = SimpleNamespace(sap_material_number="M", sap_plant_code="P", **{name: name for name in OAR_COLUMNS})
    context = MaterialContext.from_feature(row)
    reached = {value for value in vars(context).values() if isinstance(value, str)}
    assert set(OAR_COLUMNS) <= reached
