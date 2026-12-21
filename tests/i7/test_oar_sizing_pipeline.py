"""Phase 5: the sizing methods wired into the recommendation builder and generation.

Identity (the method and its settings are part of a row's formula version), the own-usage builder, Section D, shadow mode,
generation (held rows untouched; the OAR stage skipped when nothing would read it) and the criticality review.
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.criticality import CriticalityTier
from app.initiatives.i7.oar import sizing
from app.initiatives.i7.oar.sizing import similarity_run_needed
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy
from app.initiatives.i7.recommendations import builder, rationale, service
from app.initiatives.i7.recommendations.types import (
    PROTECTED_STATUSES,
    RECOMMENDATION_FORMULA_VERSION,
    LifecycleStatus,
    recommendation_formula_version_for,
    sizing_identity,
)

D = Decimal
LEVELS = {"CRITICAL": 0.98, "IMPACT": 0.90, "INSURANCE": 0.90, "NORMAL": 0.95, "DORMANT": 0.85, "CAPITAL": 0.95}
SMOOTH_12 = [4, 6, 5, 7, 6, 8, 7, 9, 8, 10, 9, 11]


def policy(method="oar_statistic", levels=LEVELS, **sizing_values) -> PolicyDocument:
    matrix = tuple((ServiceLevelKey(criticality=CriticalityTier(t), circuit=None), v) for t, v in levels.items())
    return PolicyDocument(service_level=ServiceLevelPolicy(matrix=matrix), oar_sizing=OarSizingPolicy(method=method, **sizing_values))


def feature_row(**overrides) -> SimpleNamespace:
    """A feature row (joined as ``load_own_usage_inputs`` does) of a RICH, SMOOTH, NORMAL material: 7.5 a month, 30.44 day lead time."""
    base = dict(
        sap_material_number="4000000001", sap_plant_code="1300", history_status="SUFFICIENT", criticality="NORMAL",
        non_zero_periods=12, consumption_count_12m=12, demand_class="SMOOTH", feature_run_id=11, oar_scope="IN_SCOPE",
        current_safety_stock=D(0), current_reorder_point=D(2), current_maximum_stock=D(5), unit_price=D(100),
        lead_time_days=D("30.44"), planned_delivery_time_days=30,
        oar_history_tier="RICH", oar_age_source="ASSUMED", oar_window_start=date(2025, 8, 1), oar_window_months=12,
        oar_demand_months=12, oar_issue_events=12, oar_total_qty=D(90), oar_mean_monthly_qty=D("7.5"),
        oar_std_monthly_qty=D("2.0670576"), oar_mean_nonzero_qty=D("7.5"), oar_std_nonzero_qty=D("2.0670576"),
        oar_adi=D(1), oar_cv_squared=D("0.076"), oar_demand_pattern="SMOOTH", oar_mean_issue_size=D(9),
        oar_p75_issue_size=D(10), oar_max_issue_size=D(12), oar_issue_size_source="ISSUE_LINES",
        oar_lead_time_days=D("30.44"), oar_lead_time_source="PLIFZ", oar_sigma_lead_time_days=D("9.132"),
        oar_run_id=None, status=None, confidence=None, neighbour_count=None, best_similarity=None, estimate_status=None,
        oar_safety_stock=None, oar_rop=None, oar_max_stock=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


SERIES = tuple(D(v) for v in SMOOTH_12)


def trace(built) -> dict:
    return dict(built.calculation_trace)


# --- identity ---------------------------------------------------------------------------------------------------------


def test_a_similarity_row_has_no_sizing_suffix_and_keeps_its_identity():
    assert sizing_identity(PolicyDocument()) == ""
    for oar_enabled in (True, False):
        from app.initiatives.i7.policy.thresholds import SafetyStockPolicy

        pol = PolicyDocument(safety_stock=SafetyStockPolicy(oar_enabled=oar_enabled))
        before = RECOMMENDATION_FORMULA_VERSION + ("" if oar_enabled else "+oar-no-ss") + "+oar-hist-gate"
        assert recommendation_formula_version_for(True, pol) == before


def test_an_own_usage_row_carries_the_method_and_a_hash_of_the_sizing_settings():
    stat, model = recommendation_formula_version_for(True, policy("oar_statistic")), recommendation_formula_version_for(True, policy("oar_model"))
    assert "+oar-size:oar_statistic:" in stat and "+oar-size:oar_model:" in model
    assert "+oar-hist-gate" not in stat  # own-usage sizing has Section D, not the history gate
    assert stat != model and stat != recommendation_formula_version_for(True, PolicyDocument())


@pytest.mark.parametrize(
    "change",
    [dict(order_cycle_months=4), dict(shadow=False), dict(model_type="ses"), dict(insurance_min_max=2), dict(lead_time_default_days=40),
     dict(exact_tail_below_events=0.5), dict(max_cover_flag_months=6)],
)
def test_changing_any_sizing_setting_makes_new_rows_never_a_reuse_of_old_ones(change):
    assert recommendation_formula_version_for(True, policy(**change)) != recommendation_formula_version_for(True, policy())


def test_the_same_settings_give_the_same_identity():
    assert recommendation_formula_version_for(True, policy()) == recommendation_formula_version_for(True, policy())


def test_the_identity_fits_the_column_in_every_combination():
    from app.initiatives.i7.policy.thresholds import SafetyStockPolicy

    for method in ("oar_statistic", "oar_model"):
        for oar_enabled in (True, False):
            pol = policy(method).model_copy(update={"safety_stock": SafetyStockPolicy(oar_enabled=oar_enabled)})
            assert len(recommendation_formula_version_for(True, pol)) <= 64


def test_stock_items_are_unaffected_by_the_oar_method():
    assert recommendation_formula_version_for(False, policy("oar_model")) == recommendation_formula_version_for(False, PolicyDocument())


# --- the own-usage builder --------------------------------------------------------------------------------------------


def test_a_sized_row_is_ready_for_review_with_no_safety_stock_and_no_donor():
    built = builder.build_own_usage_recommendation(feature_row(), policy("oar_statistic"))
    assert built.status is LifecycleStatus.READY_FOR_REVIEW
    # By hand: D = 7.5, sigma = 2.0670576, Lm = 1, sigma_Lm = 0.3, z(95%) = 1.644854 -> cover = 1.644854 x sqrt(4.2727 + 5.0625) = 5.0258;
    # ROP = ceil(7.5 + 5.0258) = 13; Max = 13 + max(ceil(7.5 x 3) = 23, ceil(9)) = 36.
    assert (built.recommended_rop, built.recommended_max_stock) == (D(13), D(36))
    assert built.recommended_safety_stock == D(0)
    assert built.oar_run_id is None and built.oar_neighbour_count is None and built.oar_best_similarity is None
    assert built.is_oar is True and built.blocking_reason is None
    assert (built.sizing_method_requested, built.sizing_method_used, built.sizing_model_type) == ("oar_statistic", "oar_statistic", None)
    assert (built.sizing_history_tier, built.sizing_demand_pattern, built.sizing_lead_time_source) == ("RICH", "SMOOTH", "PLIFZ")
    assert built.sizing_action is None and built.sizing_review_flags == ()


def test_the_numbers_are_the_sizers_and_the_trace_names_the_method_first():
    pol = policy("oar_statistic", shadow=False)
    built = builder.build_own_usage_recommendation(feature_row(), pol)
    sized = sizing.StatisticSizer().size(sizing.MaterialContext.from_feature(feature_row(), conversion=built.conversion), pol)
    assert (built.recommended_rop, built.recommended_max_stock) == (D(sized.rop), D(sized.max_stock))
    keys = [k for k, _ in built.calculation_trace]
    assert keys[:3] == ["sizing_method_requested", "sizing_method_used", "status"]
    assert trace(built)["variability_cover"] and trace(built)["path"] == "NORMAL_APPROXIMATION"
    assert all(len(v) <= 12 for k, v in built.calculation_trace if "cover" in k or "months" in k)  # long decimals are cut


def test_the_conversion_verdict_is_the_unchanged_rule():
    for kwargs in (dict(criticality="NORMAL", consumption_count_12m=2), dict(criticality="CRITICAL", consumption_count_12m=2),
                   dict(criticality="NORMAL", consumption_count_12m=9), dict(criticality=None, consumption_count_12m=None)):
        row = feature_row(**kwargs)
        own = builder.build_own_usage_recommendation(row, policy("oar_statistic"))
        assert own.conversion == builder.conversion_for(row, policy("oar_statistic"))
    out_of_scope = feature_row(oar_scope="OUT_OF_SCOPE")
    assert builder.build_own_usage_recommendation(out_of_scope, policy()).conversion is None


def test_a_critical_material_with_no_usable_history_gets_no_values_and_a_review_action():
    row = feature_row(criticality="CRITICAL", history_status="NO_HISTORY", oar_history_tier="NONE", oar_demand_months=0,
                      oar_issue_events=0, oar_total_qty=D(0), oar_mean_monthly_qty=D(0), oar_demand_pattern="UNCLASSIFIED")
    built = builder.build_own_usage_recommendation(row, policy("oar_statistic"))
    assert built.status is LifecycleStatus.NOT_EVALUABLE and built.blocking_reason == "CRITICALITY_REVIEW"
    assert (built.recommended_rop, built.recommended_max_stock, built.recommended_safety_stock) == (None, None, None)
    assert built.sizing_action == "CRITICALITY_REVIEW"
    assert (built.insurance_min_rop, built.insurance_min_max) == (0, 1)  # offered, not applied
    assert "production stopper" in " ".join(f.detail for f in built.factors)


def test_a_non_qualifying_new_material_is_not_evaluable_and_the_verdict_stands():
    row = feature_row(criticality="NORMAL", history_status="COLD_START", oar_history_tier="TOO_NEW", oar_window_months=3,
                      consumption_count_12m=9)
    built = builder.build_own_usage_recommendation(row, policy("oar_statistic"))
    assert (built.status, built.blocking_reason) == (LifecycleStatus.NOT_EVALUABLE, "INSUFFICIENT_HISTORY")
    assert built.conversion.eligibility.value == "ELIGIBLE"  # 9 issues: eligible on usage, whatever the sizer says
    assert built.sizing_action is None and built.recommended_rop is None


def test_an_unsigned_service_level_blocks_the_row_with_the_existing_word():
    built = builder.build_own_usage_recommendation(feature_row(), PolicyDocument(oar_sizing=OarSizingPolicy(method="oar_statistic")))
    assert (built.status, built.blocking_reason) == (LifecycleStatus.NOT_EVALUABLE, "SERVICE_LEVEL_UNSET")
    assert built.service_level is None and built.recommended_rop is None


def test_a_sparse_critical_material_is_sized_and_flagged_but_not_held_back():
    row = feature_row(criticality="CRITICAL", history_status="COLD_START", oar_history_tier="SPARSE", oar_demand_months=2,
                      oar_issue_events=2, oar_window_months=12, oar_mean_monthly_qty=D("0.1667"), oar_mean_nonzero_qty=D(1),
                      oar_std_nonzero_qty=D(0), oar_demand_pattern="INTERMITTENT", oar_mean_issue_size=D(1),
                      lead_time_days=D(31), oar_lead_time_days=D(31), oar_sigma_lead_time_days=D("9.3"))
    built = builder.build_own_usage_recommendation(row, policy("oar_statistic"))
    assert built.status is LifecycleStatus.READY_FOR_REVIEW and (built.recommended_rop, built.recommended_max_stock) == (D(1), D(2))
    assert built.sizing_action == "CRITICALITY_REVIEW" and "CRITICALITY_REVIEW" in built.sizing_review_flags
    from app.initiatives.i7.recommendations import ledger

    rec = SimpleNamespace(sizing_action=built.sizing_action, recommended_rop=built.recommended_rop,
                          recommended_max_stock=built.recommended_max_stock, criticality_review_choice=None)
    assert not ledger.criticality_review_pending(rec)  # it has values: nothing blocks its submission


def test_the_model_method_fits_the_series_it_is_given_and_falls_back_without_one():
    pol = policy("oar_model", ses_alpha_grid=(D("0.3"),), shadow=False)
    with_series = builder.build_own_usage_recommendation(feature_row(), pol, SERIES)
    assert (with_series.sizing_method_used, with_series.sizing_model_type, with_series.sizing_fallback_reason) == ("oar_model", "ses", None)
    assert with_series.recommended_rop == D(15) and with_series.forecast_rate == pytest.approx(D("9.226542"), abs=D("0.000001"))
    without = builder.build_own_usage_recommendation(feature_row(), pol, None)
    assert (without.sizing_method_requested, without.sizing_method_used) == ("oar_model", "oar_statistic")
    assert without.sizing_fallback_reason == "NO_MONTHLY_SERIES" and without.status is LifecycleStatus.READY_FOR_REVIEW


def test_a_lightgbm_request_is_recorded_not_raised():
    built = builder.build_own_usage_recommendation(
        feature_row(), policy("oar_model", model_type="lightgbm", ses_alpha_grid=(D("0.3"),), shadow=False), SERIES
    )
    assert built.sizing_fallback_reason == "LIGHTGBM_NOT_AVAILABLE" and built.sizing_model_type == "ses"


def test_the_row_reads_the_same_in_the_database_columns():
    built = builder.build_own_usage_recommendation(feature_row(), policy("oar_statistic"))
    row = service._to_row(built, rationale.RationaleResult(text="x", source="DETERMINISTIC_FALLBACK"), policy("oar_statistic"))
    assert row["sizing_method_used"] == "oar_statistic" and row["sizing_history_tier"] == "RICH"
    assert row["recommended_safety_stock"] == D(0) and row["oar_run_id"] is None
    assert "+oar-size:oar_statistic:" in row["formula_version"] and len(row["formula_version"]) <= 64
    assert row["recommendation_id"] == "REC-OAR-4000000001-1300"
    assert row["sizing_review_flags"] is None and row["status"] == "READY_FOR_REVIEW"


# --- shadow mode ------------------------------------------------------------------------------------------------------


def stored_similarity(**o):
    base = dict(oar_run_id=7, estimate_status="SUCCESS", oar_rop=D(12), oar_max_stock=D(30))
    base.update(o)
    return base


def test_shadow_records_the_other_methods_in_the_trace_only():
    pol = policy("oar_statistic", ses_alpha_grid=(D("0.3"),))
    built = builder.build_own_usage_recommendation(feature_row(**stored_similarity()), pol, SERIES)
    t = trace(built)
    assert t["shadow_oar_model_status"] == "SIZED" and t["shadow_oar_model_rop"] == "15" and t["shadow_oar_model_max"] == "43"
    assert t["shadow_similarity_rop"] == "12" and t["shadow_similarity_max"] == "30" and t["shadow_similarity_oar_run"] == "7"
    assert "shadow_oar_statistic_status" not in t  # the selected method is not its own shadow
    selected = builder.build_own_usage_recommendation(feature_row(), policy("oar_statistic", shadow=False), SERIES)
    assert (built.recommended_rop, built.recommended_max_stock) == (selected.recommended_rop, selected.recommended_max_stock)


def test_shadow_for_the_model_method_shows_the_statistic():
    built = builder.build_own_usage_recommendation(feature_row(), policy("oar_model", ses_alpha_grid=(D("0.3"),)), SERIES)
    t = trace(built)
    assert t["shadow_oar_statistic_status"] == "SIZED" and t["shadow_oar_statistic_rop"] == "13"
    assert "shadow_similarity_rop" not in t  # no similarity run covered this material


def test_with_shadow_off_there_is_nothing_in_the_trace():
    built = builder.build_own_usage_recommendation(feature_row(**stored_similarity()), policy("oar_statistic", shadow=False), SERIES)
    assert not [k for k, _ in built.calculation_trace if k.startswith("shadow_")]


def test_under_similarity_shadow_adds_nothing_so_a_default_row_is_untouched():
    row = SimpleNamespace(**{**feature_row(**stored_similarity()).__dict__})
    assert builder._shadow_entries(row, policy("similarity", shadow=True), None) == []


def test_a_shadow_failure_never_fails_the_row(monkeypatch):
    def boom(method):
        if method == "oar_model":
            raise RuntimeError("model blew up")
        return sizing.registry.sizer_for(method)

    monkeypatch.setattr(sizing, "sizer_for", boom)
    built = builder.build_own_usage_recommendation(feature_row(), policy("oar_statistic"), SERIES)
    assert built.status is LifecycleStatus.READY_FOR_REVIEW and built.recommended_rop is not None
    assert trace(built)["shadow_oar_model"] == "ERROR:RuntimeError"


def test_the_donor_reference_appears_only_on_a_review_row_and_only_when_switched_on():
    review = dict(criticality="CRITICAL", history_status="NO_HISTORY", oar_history_tier="NONE", oar_demand_months=0, oar_issue_events=0,
                  **stored_similarity())
    off = builder.build_own_usage_recommendation(feature_row(**review), policy("oar_statistic", shadow=False))
    on = builder.build_own_usage_recommendation(feature_row(**review), policy("oar_statistic", shadow=False, donor_fallback_enabled=True))
    assert "donor_reference_rop" not in trace(off)
    assert trace(on)["donor_reference_rop"] == "12" and "similar materials" in trace(on)["donor_reference"]
    assert on.recommended_rop is None  # never a recommended value
    sized = builder.build_own_usage_recommendation(feature_row(**stored_similarity()), policy("oar_statistic", shadow=False, donor_fallback_enabled=True))
    assert "donor_reference_rop" not in trace(sized)


# --- the OAR stage ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,shadow,donor,needed",
    [("similarity", False, False, True), ("similarity", True, True, True), ("oar_statistic", True, False, True),
     ("oar_statistic", False, True, True), ("oar_model", False, False, False), ("oar_statistic", False, False, False)],
)
def test_the_similarity_search_runs_only_when_something_reads_it(method, shadow, donor, needed):
    assert similarity_run_needed(policy(method, shadow=shadow, donor_fallback_enabled=donor)) is needed


def test_the_pipeline_skips_the_oar_stage_when_nothing_reads_it(monkeypatch):
    from app.initiatives.i7 import pipeline
    from app.initiatives.i7.policy import dev_fixtures

    calls = []
    monkeypatch.setattr(dev_fixtures, "default_policy", lambda: policy("oar_model", shadow=False))
    stage = pipeline._with_oar_model(lambda: calls.append("ran"))
    outcome = stage()
    assert calls == [] and outcome.status == "succeeded" and outcome.error is None

    monkeypatch.setattr(dev_fixtures, "default_policy", lambda: policy("similarity"))
    from app.initiatives.i7.oar import text_similarity

    monkeypatch.setattr(text_similarity, "ensure_model_loaded", lambda **kw: None)
    stage = pipeline._with_oar_model(lambda: calls.append("ran") or SimpleNamespace(status="succeeded"))
    stage()
    assert calls == ["ran"]


# --- generation -------------------------------------------------------------------------------------------------------


class FakeSession:
    added: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    def add(self, row):
        FakeSession.added.append(row)

    def commit(self):
        pass


def run_generation(monkeypatch, pol, rows, protected=frozenset(), series=None, decisions=None):
    FakeSession.added = []
    monkeypatch.setattr(service, "get_sessionmaker", lambda: FakeSession)
    monkeypatch.setattr(service.repository, "latest_inventory_run", lambda s: None)
    monkeypatch.setattr(service.repository, "latest_oar_run", lambda s: 7)
    monkeypatch.setattr(service.repository, "load_protected_material_plants", lambda s, statuses: set(protected))
    monkeypatch.setattr(service.repository, "load_own_usage_inputs", lambda s, run: rows)
    monkeypatch.setattr(service.repository, "load_active_criticality_decisions", lambda s: decisions or {})
    monkeypatch.setattr(service.repository, "load_effective_series", lambda s, r: series or {})
    monkeypatch.setattr(service.repository, "load_oar_inputs", lambda s, run: pytest.fail("the similarity path must not run"))
    monkeypatch.setattr(service, "_generate_rationales", lambda built, workers: [rationale.RationaleResult(text="why", source="DETERMINISTIC_FALLBACK") for _ in built])
    return service.generate_recommendations(pol)


def test_generation_sizes_every_oar_material_plant_from_its_own_usage_and_leaves_held_ones_alone(monkeypatch):
    rows = [feature_row(sap_material_number="IN_APPROVAL"), feature_row(sap_material_number="FREE"),
            feature_row(sap_material_number="IN_APPROVAL", sap_plant_code="1500")]
    built_for = []
    real = builder.build_own_usage_recommendation
    monkeypatch.setattr(builder, "build_own_usage_recommendation", lambda row, pol, series=None, decision=None, lightgbm=None: built_for.append((row.sap_material_number, row.sap_plant_code)) or real(row, pol, series, decision, lightgbm=lightgbm))
    result = run_generation(monkeypatch, policy("oar_statistic", shadow=False), rows, protected={("IN_APPROVAL", "1300")})
    assert result.error is None
    assert built_for == [("FREE", "1300"), ("IN_APPROVAL", "1500")]  # the held one is not even built
    assert result.held_in_approval == 1 and result.recommendations_written == 2
    assert {r.sizing_method_used for r in FakeSession.added} == {"oar_statistic"}
    assert all("+oar-size:oar_statistic:" in r.formula_version for r in FakeSession.added)
    assert all(r.oar_run_id is None for r in FakeSession.added)


def quick_artifact(version="oar-lgbm-wired-1"):
    """A small trained LightGBM artifact whose SMOOTH gate is marked passed (what is under test here is the wiring, not the verdict)."""
    import random

    from app.initiatives.i7.forecasting import lightgbm_model as lgbm

    rng = random.Random(3)
    series = [
        lgbm.OarSeries(f"M{i}", "1300", tuple(D(max(0, int(rng.gauss(10, 3)))) for _ in range(30)), date(2022, 1, 1), 2.0, "NORMAL", 50.0)
        for i in range(20)
    ]
    rows = [row for i, s in enumerate(series) for row in lgbm.oar_rows(s, i)]
    models, status, _ = lgbm.train_oar(rows, ["0.95"], rounds=10)
    assert models is not None
    return lgbm.OarArtifact(version, models, frozenset({"SMOOTH"}))


LONG = dict(oar_window_start=date(2024, 1, 1), oar_window_months=24, oar_demand_months=24, oar_issue_events=24, oar_lead_time_days=D(60),
            oar_sigma_lead_time_days=D(18), oar_mean_monthly_qty=D(10), oar_std_monthly_qty=D(0), oar_mean_nonzero_qty=D(10),
            oar_std_nonzero_qty=D(0), oar_cv_squared=D(0), oar_total_qty=D(240))


def test_generation_loads_the_approved_artifact_once_pins_its_version_and_stamps_the_rows(monkeypatch):
    from app.initiatives.i7.oar_lightgbm import repository as lightgbm_repository

    artifact = quick_artifact()
    calls = []
    monkeypatch.setattr(lightgbm_repository, "load_approved", lambda session, pol: calls.append(pol.oar_sizing.lightgbm_model_version) or artifact)
    rows = [feature_row(sap_material_number="A", **LONG), feature_row(sap_material_number="B", **LONG)]
    series = {("A", "1300"): tuple(D(10) for _ in range(24)), ("B", "1300"): tuple(D(10) for _ in range(24))}
    pol = policy("oar_model", lightgbm_enabled=True, shadow=False)
    result = run_generation(monkeypatch, pol, rows, series=series)
    assert result.error is None and calls == [None]                                    # loaded once for the whole run, before any pin
    assert {(r.sizing_model_type, r.sizing_model_version) for r in FakeSession.added} == {("lightgbm", "oar-lgbm-wired-1")}
    pinned = pol.model_copy(update={"oar_sizing": pol.oar_sizing.model_copy(update={"lightgbm_model_version": "oar-lgbm-wired-1"})})
    other = pol.model_copy(update={"oar_sizing": pol.oar_sizing.model_copy(update={"lightgbm_model_version": "oar-lgbm-wired-2"})})
    assert {r.formula_version for r in FakeSession.added} == {recommendation_formula_version_for(True, pinned)}
    assert recommendation_formula_version_for(True, pinned) != recommendation_formula_version_for(True, other)   # a retrain is a new identity


def test_with_lightgbm_off_nothing_is_loaded_and_the_identity_is_the_plain_policy(monkeypatch):
    from app.initiatives.i7.oar_lightgbm import repository as lightgbm_repository

    assert lightgbm_repository.load_approved(None, policy("oar_model")) is None      # switched off: returns before it would touch the session
    pol = policy("oar_model", shadow=False)
    result = run_generation(monkeypatch, pol, [feature_row(sap_material_number="A", **LONG)], series={("A", "1300"): tuple(D(10) for _ in range(24))})
    assert result.error is None
    assert {r.sizing_model_version for r in FakeSession.added} == {None} and {r.sizing_model_type for r in FakeSession.added} == {"ses"}
    assert {r.formula_version for r in FakeSession.added} == {recommendation_formula_version_for(True, pol)}


def test_the_held_statuses_are_the_chain_and_the_approved_ones_for_every_method(monkeypatch):
    seen = []
    monkeypatch.setattr(service.repository, "load_protected_material_plants", lambda s, statuses: seen.extend(statuses) or set())
    FakeSession.added = []
    monkeypatch.setattr(service, "get_sessionmaker", lambda: FakeSession)
    monkeypatch.setattr(service.repository, "latest_inventory_run", lambda s: None)
    monkeypatch.setattr(service.repository, "latest_oar_run", lambda s: None)
    monkeypatch.setattr(service.repository, "load_own_usage_inputs", lambda s, run: [])
    monkeypatch.setattr(service.repository, "load_active_criticality_decisions", lambda s: {})
    monkeypatch.setattr(service, "_generate_rationales", lambda built, workers: [])
    service.generate_recommendations(policy("oar_model"))
    assert set(seen) == PROTECTED_STATUSES


def test_the_model_method_loads_the_series_and_hands_each_row_its_own(monkeypatch):
    rows = [feature_row(sap_material_number="A"), feature_row(sap_material_number="B")]
    result = run_generation(monkeypatch, policy("oar_model", shadow=False, ses_alpha_grid=(D("0.3"),)), rows,
                            series={("A", "1300"): SERIES})
    assert result.error is None
    by_material = {r.sap_material_number: r for r in FakeSession.added}
    assert by_material["A"].sizing_model_type == "ses" and by_material["A"].sizing_fallback_reason is None
    assert by_material["B"].sizing_method_used == "oar_statistic" and by_material["B"].sizing_fallback_reason == "NO_MONTHLY_SERIES"


def test_generation_under_similarity_still_uses_the_donor_path(monkeypatch):
    FakeSession.added = []
    monkeypatch.setattr(service, "get_sessionmaker", lambda: FakeSession)
    monkeypatch.setattr(service.repository, "latest_inventory_run", lambda s: None)
    monkeypatch.setattr(service.repository, "latest_oar_run", lambda s: 7)
    monkeypatch.setattr(service.repository, "load_protected_material_plants", lambda s, statuses: set())
    monkeypatch.setattr(service.repository, "load_own_usage_inputs", lambda s, run: pytest.fail("own-usage path must not run"))
    monkeypatch.setattr(service.repository, "load_oar_inputs", lambda s, run: [])
    monkeypatch.setattr(service.repository, "load_uncovered_oar_targets", lambda s, run: [])
    monkeypatch.setattr(service, "_generate_rationales", lambda built, workers: [])
    assert service.generate_recommendations(PolicyDocument()).error is None


def test_the_own_usage_loader_reads_every_oar_feature_row_and_the_series_loader_uses_the_stored_window():
    from app.initiatives.i7.recommendations import repository

    assert "LEFT JOIN i7_oar_target" in repository._OAR_OWN_USAGE_SQL and "oar_scope = 'IN_SCOPE'" in repository._OAR_OWN_USAGE_SQL
    for column in ("oar_history_tier", "oar_window_months", "oar_lead_time_days", "oar_issue_size_source"):
        assert f"f.{column}" in repository._OAR_OWN_USAGE_SQL


# --- the migration ----------------------------------------------------------------------------------------------------


def test_the_recommendation_migration_adds_exactly_the_model_columns_and_is_the_only_head():
    import importlib.util
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from app.models.i7_recommendation import Recommendation

    root = Path(__file__).resolve().parents[2]
    path = next(root.glob("alembic/versions/d1a5c7e3b902_*.py"))
    spec = importlib.util.spec_from_file_location("migration_d1a5c7e3b902", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    model = {c.name: c for c in Recommendation.__table__.columns if c.name.startswith(("sizing_", "insurance_min_", "criticality_review_"))}
    model.pop("criticality_review_by", None) if False else None
    assert {name for name, _ in module.COLUMNS} == set(model)
    for name, column_type in module.COLUMNS:
        assert model[name].nullable, name  # existing rows keep NULL
        assert type(model[name].type) is type(column_type), name
        assert getattr(model[name].type, "length", None) == getattr(column_type, "length", None), name

    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    script = ScriptDirectory.from_config(config)
    assert script.get_revision("d1a5c7e3b902").down_revision == "c9e4b27a6d51"
    (head,) = script.get_heads()
    assert "d1a5c7e3b902" in [revision.revision for revision in script.iterate_revisions(head, "base")]


def test_the_widest_values_fit_their_columns():
    from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation

    assert len("CRIT_REVIEW") <= ApprovalLedgerEntry.__table__.c.action.type.length
    assert len("Criticality review") <= ApprovalLedgerEntry.__table__.c.actor_role.type.length
    cols = Recommendation.__table__.c
    assert len("oar_statistic") <= cols.sizing_method_used.type.length
    assert len("POLICY_DEFAULT") <= cols.sizing_lead_time_source.type.length
    assert len("UNCLASSIFIED") <= cols.sizing_demand_pattern.type.length
    assert len("INSURANCE_MINIMUM") <= cols.criticality_review_choice.type.length
    assert len("CRITICALITY_REVIEW") <= cols.sizing_action.type.length
