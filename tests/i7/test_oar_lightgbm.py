"""LightGBM for OAR sizing (Phase 4): the ``lead-time-demand-1`` features, training, the rolling-origin gate, the artifact table, the sizer and the command.

``lightgbm`` is imported unconditionally: if it cannot be imported these tests ERROR, they never skip (the design says LightGBM tests must not
silently skip). Expected figures come from the stated inputs (features and gate arithmetic by hand); the models themselves are checked by their
properties (determinism, round trip, coverage, additivity), not by pinning learned numbers. Service levels are the test's own, illustrative.
"""

import json
import math
import random
from datetime import date, datetime, timezone
from decimal import Decimal

import lightgbm  # noqa: F401  -- a hard import on purpose: no silent skip
import numpy as np
import pytest
from sqlalchemy import MetaData, create_engine, inspect
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.criticality import CriticalityTier
from app.initiatives.i7.forecasting import lightgbm_model as lgbm
from app.initiatives.i7.forecasting.series import PreparedSeries
from app.initiatives.i7.forecasting.types import ModelStatus
from app.initiatives.i7.oar.sizing import MaterialContext, ModelSizer, SizingStatus
from app.initiatives.i7.oar_lightgbm import repository, training
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy
from app.initiatives.i7.recommendations.types import sizing_identity
from app.models.i7_oar import OarLightgbmModel

D = Decimal
LEVELS = {"CRITICAL": 0.98, "IMPACT": 0.90, "INSURANCE": 0.90, "NORMAL": 0.95, "DORMANT": 0.85, "CAPITAL": 0.95}
ROUNDS = 30


def policy(levels=LEVELS, **sizing) -> PolicyDocument:
    matrix = tuple((ServiceLevelKey(criticality=CriticalityTier(t), circuit=None), v) for t, v in levels.items())
    sizing.setdefault("model_type", "auto")
    sizing.setdefault("lightgbm_enabled", True)
    return PolicyDocument(service_level=ServiceLevelPolicy(matrix=matrix), oar_sizing=OarSizingPolicy(method="oar_model", **sizing))


def corpus(n=40, months=30, seed=5, lead=1.0) -> list[lgbm.OarSeries]:
    """Seasonal demand (the quiet months carry an eighth of the busy ones), so a model that sees the month has something to learn."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        scale = rng.choice([8, 12, 16])
        values = []
        for m in range(months):
            hot = (m % 12 + 1) in (4, 5, 6, 10, 11, 12)
            values.append(D(max(0, int(rng.gauss(scale if hot else scale / 8, scale * 0.15)))))
        out.append(lgbm.OarSeries(f"M{i}", "1300", tuple(values), date(2022, 1, 1), lead, rng.choice(["NORMAL", "CRITICAL"]), 20.0 + i))
    return out


@pytest.fixture(scope="module")
def trained_models() -> lgbm.OarModels:
    rows = [row for i, series in enumerate(corpus()) for row in lgbm.oar_rows(series, i)]
    models, status, detail = lgbm.train_oar(rows, ["0.95", "0.98", "0.9"], rounds=ROUNDS)
    assert status is ModelStatus.SUCCESS, detail
    return models


# --- the stock-item model is untouched ---------------------------------------------------------------------------------------


def test_the_stock_item_features_and_version_are_unchanged():
    """History 0,0,5,0,3 and an April row: count 5, 0 months since demand, rolling sums 8 / 8 / 8 (3: 5+0+3), 2 non-zero months of mean 4,
    ADI 5/2, CV^2 = sample variance 2 / mean^2 16 = 0.125, month 4, quarter 2."""
    assert lgbm.FEATURE_VERSION == "demand-only-1" and len(lgbm.FEATURE_NAMES) == 11
    assert lgbm.build_features([D(0), D(0), D(5), D(0), D(3)], 4) == [5.0, 0.0, 8.0, 8.0, 8.0, 2.0, 4.0, 2.5, 0.125, 4.0, 2.0]
    series = PreparedSeries(
        points=tuple(__import__("types").SimpleNamespace(period=date(2024, m, 1), quantity=D(q)) for m, q in enumerate([0, 0, 5, 0, 3], start=1)), unit=None
    )
    rows = lgbm.rows_for_series(series)
    assert [r.target for r in rows] == [0.0, 3.0] and rows[0].features == lgbm.build_features([D(0), D(0), D(5)], 4)


def test_the_stock_item_trainer_is_still_deterministic_and_still_refuses_without_a_quantile():
    series = [PreparedSeries(points=tuple(__import__("types").SimpleNamespace(period=date(2023, 1 + m % 12, 1), quantity=D((m * 7) % 5)) for m in range(13)), unit=None) for _ in range(12)]
    first, status, _ = lgbm.train(series, 0.7)
    again, _, _ = lgbm.train(series, 0.7)
    assert status is ModelStatus.SUCCESS and first.feature_version == "demand-only-1"
    x = np.array([lgbm.build_features([D(1), D(0), D(2), D(0)], 5)], dtype=float)
    assert first.booster.predict(x)[0] == again.booster.predict(x)[0]
    assert lgbm.train(series, None)[1] is ModelStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET


# --- lead-time-demand-1 features and rows ------------------------------------------------------------------------------------


def test_the_oar_features_are_the_demand_features_plus_four():
    """Lead time 1.5 months -> horizon 2; CRITICAL is code 0; price 100 -> log10 = 2. A missing criticality or price is NaN, never imputed."""
    history = [D(0), D(0), D(5), D(0), D(3)]
    features = lgbm.oar_features(history, 4, 1.5, "CRITICAL", 100.0)
    assert features[:11] == lgbm.build_features(history, 4) and features[11:] == [1.5, 2.0, 0.0, 2.0]
    assert lgbm.OAR_FEATURE_VERSION == "lead-time-demand-1" and len(lgbm.OAR_FEATURE_NAMES) == len(features) == 15
    missing = lgbm.oar_features(history, 4, 1.5, None, None)
    assert math.isnan(missing[13]) and math.isnan(missing[14])
    assert math.isnan(lgbm.oar_features(history, 4, 1.5, "SOMETHING-ELSE", 0)[13]) and lgbm.oar_features(history, 4, 1.5, " normal ", 1.0)[13] == 3.0


def test_rows_by_hand_and_no_row_sees_its_own_future():
    """10 months 1..10, lead time 1.5 -> H = 2, first origin 6. Origins 6..9. Origin 6: next = 7, lead-time demand = 7 + 8 = 15.
    Origin 8: 9 + 10 = 19. Origin 9: next = 10 and the series ends before two months: no lead-time-demand target."""
    series = lgbm.OarSeries("M", "1300", tuple(D(v) for v in range(1, 11)), date(2024, 1, 1), 1.5, "NORMAL", 10.0)
    rows = lgbm.oar_rows(series)
    assert [(r.origin, r.next_target, r.ltd_target) for r in rows] == [(6, 7.0, 15.0), (7, 8.0, 17.0), (8, 9.0, 19.0), (9, 10.0, None)]
    assert [r.origin_month for r in rows] == [2024 * 12 + 6 + k for k in range(4)] and {r.horizon for r in rows} == {2}
    changed = lgbm.OarSeries("M", "1300", tuple(D(v) if i < 6 else D(999) for i, v in enumerate(range(1, 11))), date(2024, 1, 1), 1.5, "NORMAL", 10.0)
    assert lgbm.oar_rows(changed)[0].features == rows[0].features   # origin 6 sees only values[:6]


# --- training and scoring -----------------------------------------------------------------------------------------------------


def test_one_quantile_model_per_level_plus_the_tweedie(trained_models):
    assert sorted(trained_models.quantile) == ["0.9", "0.95", "0.98"] and trained_models.model_count == 4
    assert trained_models.feature_version == "lead-time-demand-1" and trained_models.feature_names == lgbm.OAR_FEATURE_NAMES
    assert trained_models.quantile["0.95"].params["alpha"] == 0.95 and trained_models.tweedie.params["objective"] == "tweedie"


def test_training_is_reproducible_and_the_text_round_trip_scores_identically(trained_models):
    rows = [row for i, series in enumerate(corpus()) for row in lgbm.oar_rows(series, i)]
    again, _, _ = lgbm.train_oar(rows, ["0.95", "0.98", "0.9"], rounds=ROUNDS)
    restored = lgbm.models_from_json(lgbm.models_to_json(trained_models))
    for row in rows[::37]:
        base = lgbm.score_oar(trained_models, row.features, "0.95")
        assert lgbm.score_oar(again, row.features, "0.95") == base
        assert lgbm.score_oar(restored, row.features, "0.95") == base
    assert restored.feature_names == lgbm.OAR_FEATURE_NAMES and sorted(restored.quantile) == sorted(trained_models.quantile)


def test_a_higher_service_level_never_asks_for_less_on_average(trained_models):
    rows = [row for i, series in enumerate(corpus()) for row in lgbm.oar_rows(series, i)]
    low = [lgbm.score_oar(trained_models, r.features, "0.9").quantile for r in rows[::11]]
    high = [lgbm.score_oar(trained_models, r.features, "0.98").quantile for r in rows[::11]]
    assert sum(high) > sum(low)


def test_the_quantile_tracks_its_service_level_on_the_training_rows(trained_models):
    """In-sample, a pinball-loss model at 0.95 covers most of what it was trained on (a loose bound: this is a smoke check of the objective)."""
    rows = [r for i, s in enumerate(corpus()) for r in lgbm.oar_rows(s, i) if r.ltd_target is not None]
    x = np.array([r.features for r in rows], dtype=float)
    predicted = trained_models.quantile["0.95"].predict(x)
    coverage = float(np.mean([r.ltd_target <= q for r, q in zip(rows, predicted)]))
    assert 0.9 <= coverage <= 1.0


def test_top_contributions_are_the_largest_and_come_from_pred_contrib(trained_models):
    row = lgbm.oar_rows(corpus()[0])[3]
    score = lgbm.score_oar(trained_models, row.features, "0.95", top=5)
    assert len(score.contributions) == 5 and all(name in lgbm.OAR_FEATURE_NAMES for name, _ in score.contributions)
    sizes = [abs(v) for _, v in score.contributions]
    assert sizes == sorted(sizes, reverse=True)
    full = trained_models.quantile["0.95"].predict(np.array([row.features]), pred_contrib=True)[0]
    assert full.sum() == pytest.approx(trained_models.quantile["0.95"].predict(np.array([row.features]))[0], abs=1e-6)   # contributions + bias = the prediction
    assert max(abs(full[:-1])) == pytest.approx(sizes[0])


def test_training_refuses_instead_of_guessing():
    rows = [row for i, series in enumerate(corpus(n=3)) for row in lgbm.oar_rows(series, i)]
    assert lgbm.train_oar(rows, [], rounds=5)[1] is ModelStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET
    assert lgbm.train_oar(rows[:5], ["0.95"], rounds=5)[1] is ModelStatus.INSUFFICIENT_HISTORY
    assert lgbm.train_oar(rows, ["1.5"], rounds=5)[1] is ModelStatus.MISSING_REQUIRED_FEATURE


def test_level_keys_and_horizons():
    assert lgbm.level_key(0.98) == lgbm.level_key("0.9800") == lgbm.level_key(D("0.98")) == "0.98"
    assert [lgbm.horizon_months(x) for x in (0.2, 1.0, 1.0000000001, 1.4, 2.0)] == [1, 1, 1, 2, 2]


# --- the gate ----------------------------------------------------------------------------------------------------------------


def test_pinball_by_hand():
    """alpha 0.8: actual 10 against 6 is under-prediction by 4 -> 0.8 x 4 = 3.2; against 12 it is over by 2 -> (1 - 0.8) x 2 = 0.4."""
    assert training.pinball(0.8, 10, 6) == pytest.approx(3.2) and training.pinball(0.8, 10, 12) == pytest.approx(0.4) and training.pinball(0.8, 10, 10) == 0


def held(actual, lgbm_q, base_q, alpha=0.8, segment="SMOOTH"):
    return [training.Held(segment, alpha, a, q, b, 0.0, 0.0, 0.0) for a, q, b in zip(actual, lgbm_q, base_q)]


def test_gate_arithmetic_by_hand():
    """Four held-out rows, alpha 0.8, actual 10 each.  LightGBM predicts 11, 9, 12, 10: errors -1, +1, -2, 0 -> pinball 0.2 + 0.8 + 0.4 + 0 = 1.4 / 4 = 0.35;
    covered (actual <= predicted): 11 yes, 9 no, 12 yes, 10 yes -> 0.75.  The baseline predicts 8 each: +2 -> 1.6 per row, 1.6 mean, coverage 0.
    Target 0.8, so LightGBM is 0.05 short."""
    rows = held([10] * 4, [11, 9, 12, 10], [8] * 4)
    loose = policy(lightgbm_min_validation_rows=4, lightgbm_coverage_tolerance=0.06)
    m = training._segment_metrics("SMOOTH", rows, loose)
    assert m["lightgbm_pinball"] == pytest.approx(0.35) and m["baseline_pinball"] == pytest.approx(1.6)
    assert (m["lightgbm_coverage"], m["baseline_coverage"], m["target_service_level"]) == (0.75, 0.0, pytest.approx(0.8))
    assert m["gate_passed"] is True and m["gate_detail"] == "passed" and m["baseline"] == "ses"

    tight = training._segment_metrics("SMOOTH", rows, policy(lightgbm_min_validation_rows=4, lightgbm_coverage_tolerance=0.02))
    assert tight["gate_passed"] is False and "coverage 0.750 is not within 0.02 of the target 0.800" in tight["gate_detail"]
    few = training._segment_metrics("SMOOTH", rows, policy(lightgbm_min_validation_rows=5, lightgbm_coverage_tolerance=0.06))
    assert few["gate_passed"] is False and "only 4 held-out rows, need 5" in few["gate_detail"]


def test_a_model_that_does_not_beat_the_baseline_fails_the_gate_however_good_its_coverage():
    rows = held([10] * 4, [11, 9, 12, 10], [10, 10, 10, 10], segment="LUMPY")        # the baseline is exact: pinball 0
    m = training._segment_metrics("LUMPY", rows, policy(lightgbm_min_validation_rows=1, lightgbm_coverage_tolerance=0.5))
    assert m["gate_passed"] is False and "pinball loss is not lower than the baseline's" in m["gate_detail"] and m["baseline"] == "sba"


def test_an_empty_segment_cannot_pass():
    assert training._segment_metrics("ERRATIC", [], policy()) == {"baseline": "ses", "rows": 0, "gate_passed": False, "gate_detail": "no held-out rows"}


def test_signed_levels_are_the_distinct_matrix_levels_and_never_defaulted():
    assert training.signed_levels(policy()) == ["0.85", "0.9", "0.95", "0.98"]
    assert training.signed_levels(PolicyDocument()) == []                 # unsigned: no quantile is assumed
    level = training.level_of("normal", policy())
    assert (level.key, level.alpha) == ("0.95", 0.95) and level.z == D("1.644854")
    assert training.level_of(None, policy()) is None and training.level_of("OBSOLETE", policy()) is None


def test_segments_come_from_the_rows_own_past():
    smooth = lgbm.oar_rows(lgbm.OarSeries("M", "1", tuple(D(10) for _ in range(12)), date(2024, 1, 1), 1.0, "NORMAL", 1.0))[0]
    slow = lgbm.oar_rows(lgbm.OarSeries("M", "1", tuple(D(v) for v in (0, 0, 0, 5, 0, 0, 0, 0, 6, 0, 0, 0)), date(2024, 1, 1), 1.0, "NORMAL", 1.0))[0]
    none_yet = lgbm.oar_rows(lgbm.OarSeries("M", "1", tuple(D(v) for v in (0,) * 6 + (4,) * 6), date(2024, 1, 1), 1.0, "NORMAL", 1.0))[0]
    p = policy()
    assert training.segment_of(smooth, p) == "SMOOTH" and training.segment_of(slow, p) == "INTERMITTENT" and training.segment_of(none_yet, p) is None


def test_folds_are_time_ordered_and_a_row_trains_only_after_its_target_ends():
    series = lgbm.OarSeries("M", "1", tuple(D(i % 4) for i in range(30)), date(2022, 1, 1), 2.0, "NORMAL", 1.0)
    rows = lgbm.oar_rows(series)
    cutoffs = training.fold_cutoffs(rows)
    assert cutoffs == sorted(cutoffs) and len(cutoffs) == 3
    months = sorted({r.origin_month for r in rows})
    assert cutoffs == sorted({months[int(len(months) * f)] for f in training.FOLD_FRACTIONS})
    last = rows[-1]
    assert last.ltd_target is None and training.known_through(last) == last.origin_month
    first = rows[0]
    assert training.known_through(first) == first.origin_month + first.horizon - 1


def test_the_baseline_is_the_production_rule_by_hand():
    """12 months of 10: SES forecasts 10 with no error. Lm = 1, sigma_Lm = 0.3 x 1 (the policy factor). z(80%) = 0.841621.
    cover = z x sqrt(1 x 0 + 10^2 x 0.3^2) = 3 z = 2.524864.  lead-time-demand quantile = 10 + 2.524864."""
    p = policy({"NORMAL": 0.8, "CRITICAL": 0.8, "IMPACT": 0.8, "INSURANCE": 0.8, "DORMANT": 0.8, "CAPITAL": 0.8})
    z = training.level_of("NORMAL", p).z
    quantile, rate = training.baseline_prediction([D(10)] * 12, "SMOOTH", D(1), p, z)
    assert rate == 10 and quantile == pytest.approx(10 + 3 * 0.841621, abs=1e-3)
    assert training.baseline_prediction([D(10)] * 8, "SMOOTH", D(1), p, z) is None          # SES needs 12 months
    assert training.baseline_prediction([D(0)] * 12, "SMOOTH", D(1), p, z) is None          # a zero forecast answers nothing


def test_evaluation_is_reproducible_and_its_gate_follows_its_own_numbers():
    p = policy({k: 0.8 if k != "NORMAL" else 0.7 for k in LEVELS}, lightgbm_min_validation_rows=50, lightgbm_coverage_tolerance=0.1)
    first = training.train_artifact(corpus(n=60), p, rounds=ROUNDS)
    again = training.train_artifact(corpus(n=60), p, rounds=ROUNDS)
    assert first.status is ModelStatus.SUCCESS and first.levels == ["0.7", "0.8"] and first.models.model_count == 3
    assert first.evaluation.segments == again.evaluation.segments and first.evaluation.folds == again.evaluation.folds
    assert len(first.evaluation.folds) == 3 and all(f["scored_against_baseline"] > 0 for f in first.evaluation.folds)
    for name, m in first.evaluation.segments.items():
        if m["rows"]:
            expected = (
                m["rows"] >= 50 and m["lightgbm_pinball"] < m["baseline_pinball"]
                and abs(m["lightgbm_coverage"] - m["target_service_level"]) <= 0.1
            )
            assert m["gate_passed"] is expected, name
    assert first.evaluation.gate_passed == bool(first.evaluation.segments_passed)
    assert (first.training_series, first.window_start, first.window_end) == (60, date(2022, 1, 1), date(2024, 6, 1))


def test_an_unsigned_matrix_trains_nothing():
    result = training.train_artifact(corpus(n=4), PolicyDocument(), rounds=5)
    assert result.status is ModelStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET and result.models is None
    assert training.train_artifact([], policy(), rounds=5).status is ModelStatus.INSUFFICIENT_HISTORY


# --- the sizer -----------------------------------------------------------------------------------------------------------------

STEADY = [D(10)] * 24


def artifact(models, passed=("SMOOTH",), version="oar-lgbm-test-1") -> lgbm.OarArtifact:
    return lgbm.OarArtifact(version, models, frozenset(passed))


def context(lightgbm=None, **overrides) -> MaterialContext:
    base = dict(
        material="1000000001", plant="1300", criticality="NORMAL", history_status="SUFFICIENT", history_tier="RICH", age_source="ASSUMED",
        window_start=date(2024, 1, 1), window_months=24, demand_months=24, issue_events=24, total_qty=D(240), mean_monthly_qty=D(10),
        std_monthly_qty=D(0), mean_nonzero_qty=D(10), std_nonzero_qty=D(0), demand_pattern="SMOOTH", mean_issue_size=D(10),
        issue_size_source="ISSUE_LINES", lead_time_days=D(60), lead_time_source="PLIFZ", sigma_lead_time_days=D(18), unit_price=D(100),
        monthly_qty=tuple(STEADY), lightgbm=lightgbm,
    )
    base.update(overrides)
    return MaterialContext(**base)


def test_lightgbm_answers_for_a_passed_pattern_and_the_numbers_are_the_models(trained_models):
    """24 months of 10, January start (so the next month is January, quarter 1), 60 day lead time (Lm = 60 / 30.44, H = 2), NORMAL, price 100.
    The features are assembled here by hand; the ROP is the 95% quantile model's output rounded up, and variability_cover is trace only."""
    lm = 60 / 30.44
    features = [24.0, 0.0, 30.0, 60.0, 120.0, 24.0, 10.0, 1.0, 0.0, 1.0, 1.0, lm, 2.0, 3.0, 2.0]
    raw = float(trained_models.quantile["0.95"].predict(np.array([features]))[0])
    rate = float(trained_models.tweedie.predict(np.array([features]))[0])
    result = ModelSizer().size(context(artifact(trained_models)), policy())
    assert result.status is SizingStatus.SIZED and (result.method_used, result.model_type, result.model_version) == ("oar_model", "lightgbm", "oar-lgbm-test-1")
    assert result.fallback_reason is None and result.safety_stock == 0
    t = result.trace
    assert D(t["lightgbm_quantile_raw"]) == pytest.approx(D(str(max(raw, 0))), abs=D("0.00001")) and D(t["forecast_monthly"]) == pytest.approx(D(str(max(rate, 0))), abs=D("0.00001"))
    assert result.rop == max(math.ceil(round(max(raw, 0), 6)), 1)
    assert D(t["variability_cover"]) == pytest.approx(D(t["lightgbm_quantile_raw"]) - D(t["expected_lead_time_demand"]), abs=D("0.00001"))
    assert D(t["expected_lead_time_demand"]) == pytest.approx(D(t["forecast_monthly"]) * D(60) / D("30.44"), abs=D("0.0001"))
    assert t["path"] == "LIGHTGBM_QUANTILE" and t["lightgbm_model_version"] == "oar-lgbm-test-1" and t["lightgbm_feature_version"] == "lead-time-demand-1"
    assert t["horizon_months"] == "2" and t["lightgbm_service_level"] == "0.95"
    assert [k for k in t if k.startswith("lightgbm_contrib_")] == [f"lightgbm_contrib_{i}" for i in range(1, 6)]
    assert result.max_stock >= result.rop


def test_a_pattern_that_did_not_pass_its_gate_is_answered_by_ses_and_says_why(trained_models):
    result = ModelSizer().size(context(artifact(trained_models, passed=("LUMPY",))), policy())
    assert (result.model_type, result.model_version) == ("ses", None) and result.fallback_reason == "LIGHTGBM_NOT_VALIDATED_FOR_SMOOTH"


def test_no_artifact_too_short_a_history_or_no_model_for_the_level_each_say_so(trained_models):
    assert ModelSizer().size(context(None), policy()).fallback_reason == "LIGHTGBM_NOT_AVAILABLE"
    short = context(artifact(trained_models), monthly_qty=tuple([D(10)] * 11), window_months=11, demand_months=11)
    assert ModelSizer().size(short, policy()).fallback_reason.startswith("LIGHTGBM_NEEDS_12_MONTHS")
    other = policy({k: 0.75 for k in LEVELS})                                  # a signed level the artifact has no quantile model for
    assert ModelSizer().size(context(artifact(trained_models)), other).fallback_reason == "LIGHTGBM_NO_MODEL_FOR_SERVICE_LEVEL"


def test_a_short_lead_time_uses_the_exact_statistic_for_lightgbm_too(trained_models):
    """1 day lead time, 24 demand months of 24: 0.033 expected events, below the 1.0 threshold: decision 5."""
    result = ModelSizer().size(context(artifact(trained_models), lead_time_days=D(1), sigma_lead_time_days=D(0)), policy())
    assert (result.method_requested, result.method_used) == ("oar_model", "oar_statistic") and result.model_type is None and result.model_version is None
    assert result.fallback_reason == "FEW_EXPECTED_EVENTS_IN_LEAD_TIME" and result.trace["fallback_from"] == "oar_model"


def test_a_scoring_failure_never_raises_it_falls_back(trained_models):
    broken = lgbm.OarModels({"0.95": object()}, trained_models.tweedie)
    result = ModelSizer().size(context(artifact(broken)), policy())
    assert result.status is SizingStatus.SIZED and result.fallback_reason == "LIGHTGBM_SCORE_FAILED"


def test_asking_for_ses_or_sba_by_name_is_never_overridden_by_lightgbm(trained_models):
    for name in ("ses", "sba"):
        result = ModelSizer().size(context(artifact(trained_models)), policy(model_type=name, exact_tail_below_events=0.1))
        assert result.model_type == name and result.model_version is None and result.fallback_reason is None


def test_lightgbm_can_be_asked_for_by_name_and_is_not_used_unless_asked_or_enabled(trained_models):
    asked = ModelSizer().size(context(artifact(trained_models)), policy(model_type="lightgbm", lightgbm_enabled=False))
    assert asked.model_type == "lightgbm"
    quiet = ModelSizer().size(context(artifact(trained_models)), policy(lightgbm_enabled=False))
    assert quiet.model_type == "ses" and quiet.fallback_reason is None            # not asked, not enabled: never even tried


def test_the_version_is_stamped_on_the_row_and_changes_the_row_identity(trained_models):
    from app.initiatives.i7.recommendations import builder

    row = type("Row", (), {})()
    for k, v in dict(sap_material_number="1000000001", sap_plant_code="1300", criticality="NORMAL", history_status="SUFFICIENT", feature_run_id=1, oar_scope="IN_SCOPE",
                     conversion_eligibility=None, consumption_count_12m=24, unit_price=D(100), current_reorder_point=D(0), current_maximum_stock=D(0),
                     current_safety_stock=D(0), oar_history_tier="RICH", oar_age_source="ASSUMED", oar_window_start=date(2024, 1, 1), oar_window_months=24,
                     oar_demand_months=24, oar_issue_events=24, oar_total_qty=D(240), oar_mean_monthly_qty=D(10), oar_std_monthly_qty=D(0),
                     oar_mean_nonzero_qty=D(10), oar_std_nonzero_qty=D(0), oar_adi=D(1), oar_cv_squared=D(0), oar_demand_pattern="SMOOTH",
                     oar_mean_issue_size=D(10), oar_p75_issue_size=D(10), oar_max_issue_size=D(10), oar_issue_size_source="ISSUE_LINES",
                     oar_lead_time_days=D(60), oar_lead_time_source="PLIFZ", oar_sigma_lead_time_days=D(18), non_zero_periods=24, demand_class="SMOOTH",
                     planned_delivery_time_days=60, lead_time_days=None).items():
        setattr(row, k, v)
    built = builder.build_own_usage_recommendation(row, policy(shadow=False), tuple(STEADY), lightgbm=artifact(trained_models))
    assert (built.sizing_model_type, built.sizing_model_version) == ("lightgbm", "oar-lgbm-test-1")
    one = policy(lightgbm_model_version="oar-lgbm-A")
    two = policy(lightgbm_model_version="oar-lgbm-B")
    assert sizing_identity(one) != sizing_identity(two) and sizing_identity(one) == sizing_identity(policy(lightgbm_model_version="oar-lgbm-A"))


def test_the_shadow_oar_model_uses_the_same_artifact(trained_models):
    """Under ``oar_statistic`` the unselected ``oar_model`` is computed into the trace, now with LightGBM; under ``oar_model`` the shadow is the statistic."""
    from app.initiatives.i7.recommendations import builder

    ctx = context(artifact(trained_models))
    no_run = type("R", (), {"oar_run_id": None})()
    own = dict(builder._shadow_entries(no_run, policy(), ctx))
    assert own["shadow_oar_statistic_status"] == "SIZED" and not any(k.startswith("shadow_oar_model") for k in own)
    stat = policy().model_copy(update={"oar_sizing": policy().oar_sizing.model_copy(update={"method": "oar_statistic", "shadow": True})})
    shadow = dict(builder._shadow_entries(no_run, stat, ctx))
    direct = ModelSizer().size(ctx, policy())
    assert shadow["shadow_oar_model_status"] == "SIZED" and int(shadow["shadow_oar_model_rop"]) == direct.rop and direct.model_type == "lightgbm"
    without = dict(builder._shadow_entries(no_run, stat, context(None)))
    assert int(without["shadow_oar_model_rop"]) == ModelSizer().size(context(None), policy()).rop     # no artifact: the chain's own answer, nothing borrowed


# --- the artifact table ---------------------------------------------------------------------------------------------------------


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    OarLightgbmModel.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def small_trained(*, passed=("SMOOTH",), tweak=True):
    p = policy({k: 0.8 if k != "NORMAL" else 0.7 for k in LEVELS}, lightgbm_min_validation_rows=50, lightgbm_coverage_tolerance=0.1)
    trained = training.train_artifact(corpus(n=40), p, rounds=15)
    assert trained.models is not None
    if tweak:  # persistence is under test here, not the verdict: set the verdict explicitly
        for name in training.SEGMENTS:
            trained.evaluation.segments.setdefault(name, {})["gate_passed"] = name in passed
    return trained, p


def test_save_writes_everything_a_later_run_needs(db):
    trained, p = small_trained()
    when = datetime(2026, 12, 22, 10, 30, 5, tzinfo=timezone.utc)
    row = repository.save_artifact(db, trained, p, now=when)
    db.commit()
    assert row.version.startswith("oar-lgbm-20261222103005-") and len(row.version) <= 64
    assert (row.feature_version, row.quantile_levels, row.model_count, row.seed) == ("lead-time-demand-1", "0.7,0.8", 3, lgbm.OAR_SEED)
    assert (row.training_series, row.training_window_start, row.training_window_end) == (40, date(2022, 1, 1), date(2024, 6, 1))
    assert json.loads(row.feature_names) == list(lgbm.OAR_FEATURE_NAMES) and set(json.loads(row.metrics)) == set(training.SEGMENTS)
    assert row.gate_passed is True and row.segments_passed == "SMOOTH" and row.policy_id == p.policy_id
    assert json.loads(row.params)["rounds"] == 15 and len(json.loads(row.params)["folds"]) == 3
    assert sorted(lgbm.models_from_json(row.models_text).quantile) == ["0.7", "0.8"]


def test_a_second_training_is_a_new_row_never_an_update(db):
    trained, p = small_trained()
    first = repository.save_artifact(db, trained, p, now=datetime(2026, 12, 22, 10, tzinfo=timezone.utc))
    second = repository.save_artifact(db, trained, p, now=datetime(2026, 12, 22, 11, tzinfo=timezone.utc))
    db.commit()
    assert first.id != second.id and first.version != second.version and len(repository.list_artifacts(db)) == 2


def test_only_an_approved_artifact_is_loaded(db):
    """Approved = the saved gate passed AND the switch is on. Latest wins; a pin picks one; a pinned artifact whose gate failed is NOT substituted."""
    passed, p = small_trained(passed=("SMOOTH", "LUMPY"))
    failed, _ = small_trained(passed=())
    old = repository.save_artifact(db, passed, p, now=datetime(2026, 12, 20, tzinfo=timezone.utc))
    new = repository.save_artifact(db, passed, p, now=datetime(2026, 12, 21, tzinfo=timezone.utc))
    bad = repository.save_artifact(db, failed, p, now=datetime(2026, 12, 22, tzinfo=timezone.utc))
    db.commit()
    assert (old.gate_passed, new.gate_passed, bad.gate_passed) == (True, True, False)

    assert repository.load_approved(db, policy(lightgbm_enabled=False)) is None                     # the human switch is off
    latest = repository.load_approved(db, policy())
    assert latest.version == new.version and latest.segments_passed == frozenset({"SMOOTH", "LUMPY"})   # newest PASSED one, not the newer failed one
    assert repository.load_approved(db, policy(lightgbm_model_version=old.version)).version == old.version
    assert repository.load_approved(db, policy(lightgbm_model_version=bad.version)) is None           # pinned but failed: never a silent substitute
    assert repository.load_approved(db, policy(lightgbm_model_version="nope")) is None


def test_with_no_artifact_or_an_unreadable_one_the_run_gets_none_and_does_not_fail(db):
    assert repository.load_approved(db, policy()) is None
    trained, p = small_trained()
    row = repository.save_artifact(db, trained, p)
    row.models_text = "{not json"
    db.commit()
    assert repository.load_approved(db, policy()) is None


def test_the_migration_creates_exactly_the_model_table_and_is_the_only_head():
    import importlib.util
    from pathlib import Path

    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[2]
    path = next(root.glob("alembic/versions/a4d7f1c82e35_*.py"))
    spec = importlib.util.spec_from_file_location("migration_a4d7f1c82e35", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
        table = inspect(connection).get_columns("i7_oar_lightgbm_model")
        assert {c["name"] for c in table} == {c.name for c in OarLightgbmModel.__table__.columns}
        for column in table:
            assert column["nullable"] == OarLightgbmModel.__table__.columns[column["name"]].nullable, column["name"]
        assert {u["name"] for u in inspect(connection).get_unique_constraints("i7_oar_lightgbm_model")} == {"uq_i7_oar_lightgbm_model_version"}
        with Operations.context(MigrationContext.configure(connection)):
            module.downgrade()
        assert "i7_oar_lightgbm_model" not in inspect(connection).get_table_names()

    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    script = ScriptDirectory.from_config(config)
    assert script.get_revision("a4d7f1c82e35").down_revision == "f3c9e5a71b24"
    (head,) = script.get_heads()
    assert "a4d7f1c82e35" in [r.revision for r in script.iterate_revisions(head, "base")]


def test_the_widest_values_fit_their_columns():
    cols = OarLightgbmModel.__table__.c
    assert len("oar-lgbm-20261222103005-0123abcd") <= cols.version.type.length
    assert len("SMOOTH,ERRATIC,INTERMITTENT,LUMPY") <= cols.segments_passed.type.length
    assert len(",".join(f"0.{i:03d}" for i in range(1, 20))) <= cols.quantile_levels.type.length
    assert len("lead-time-demand-1") <= cols.feature_version.type.length
    from app.models.i7_recommendation import Recommendation

    assert len("oar-lgbm-20261222103005-0123abcd") <= Recommendation.__table__.c.sizing_model_version.type.length
    assert len("lightgbm") <= Recommendation.__table__.c.sizing_model_type.type.length


# --- the command ------------------------------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _sqlite_returns_dates_as_text(monkeypatch):
    """The existing raw-SQL loaders return DATE columns as ``date`` on SQL Server but as ISO text on SQLite; only this test database does that."""
    from app.initiatives.i7.features import oar_window

    original = oar_window.first_of_month
    monkeypatch.setattr(oar_window, "first_of_month", lambda v: original(date.fromisoformat(v) if isinstance(v, str) else v))


@pytest.fixture
def seeded(monkeypatch):
    from app.initiatives.i7.oar_lightgbm import __main__ as cli
    from app.initiatives.i7.policy import dev_fixtures
    from app.models.i7_features import MaterialFeature
    from app.models.i7_oar import OarTargetResult
    from app.models.i7_staging import StagedConsumption

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in (MaterialFeature, OarTargetResult, StagedConsumption, OarLightgbmModel):
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    with Session(engine) as session:
        for i, series in enumerate(corpus(n=30, months=24, lead=2.0)):
            session.add(MaterialFeature(
                sap_material_number=series.material, sap_plant_code="1300", feature_run_id=1, history_status="SUFFICIENT", data_sufficiency="FULL",
                adi_status="OK", cv_squared_status="OK", oar_scope="IN_SCOPE", criticality=series.criticality, unit_price=D(series.unit_price),
                oar_history_tier="RICH", oar_window_start=date(2022, 1, 1), oar_window_months=24, oar_lead_time_days=D("60.88"),
                oar_lead_time_source="PLIFZ", oar_sigma_lead_time_days=D(18),
            ))
            for m, value in enumerate(series.values):
                session.add(StagedConsumption(sap_material_number=series.material, sap_plant_code="1300", period=date(2022 + m // 12, m % 12 + 1, 1),
                                              quantity=value, issue_count=1, staging_run_id=1, source_table="t"))
        session.commit()
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: (lambda: Session(engine)))
    monkeypatch.setattr(cli, "configure_logging", lambda settings: None)
    monkeypatch.setattr(dev_fixtures, "default_policy", lambda: policy(lightgbm_enabled=False, lightgbm_min_validation_rows=20, lightgbm_coverage_tolerance=0.2))
    return cli, engine


def test_the_corpus_is_the_oar_feature_rows_with_their_effective_window(seeded):
    _, engine = seeded
    with Session(engine) as session:
        series, skipped = repository.load_corpus(session, policy())
    assert len(series) == 30 and skipped == {} and all(len(s.values) == 24 for s in series)
    first = series[0]
    assert first.first_period == date(2022, 1, 1) and first.lead_time_months == pytest.approx(60.88 / 30.44) and first.unit_price == 20.0


def test_a_dry_run_validates_and_prints_the_gate_but_saves_nothing(seeded, capsys):
    cli, engine = seeded
    assert cli.main(["train", "--dry-run", "--rounds", "10"]) == 0
    out = capsys.readouterr().out
    assert "30 material-plants to train on" in out and "Held-out rolling-origin results" in out and "dry run: nothing saved" in out
    with Session(engine) as session:
        assert session.query(OarLightgbmModel).count() == 0


def test_training_saves_one_new_artifact_and_says_where_it_may_be_used(seeded, capsys):
    cli, engine = seeded
    assert cli.main(["train", "--rounds", "10"]) == 0
    out = capsys.readouterr().out
    with Session(engine) as session:
        (row,) = session.query(OarLightgbmModel).all()
        assert f"saved {row.version}" in out and "I7_OAR_LIGHTGBM_ENABLED=true" in out
        assert row.gate_passed == bool(row.segments_passed) and row.feature_version == "lead-time-demand-1" and row.training_series == 30
    assert cli.main(["list"]) == 0 and row.version in capsys.readouterr().out


def test_an_unsigned_matrix_is_refused_with_its_reason_and_nothing_is_saved(seeded, monkeypatch, capsys):
    cli, engine = seeded
    from app.initiatives.i7.policy import dev_fixtures

    monkeypatch.setattr(dev_fixtures, "default_policy", lambda: PolicyDocument())
    assert cli.main(["train"]) == 2
    assert "NOT TRAINED: NOT_EVALUABLE_SERVICE_LEVEL_UNSET" in capsys.readouterr().out
    with Session(engine) as session:
        assert session.query(OarLightgbmModel).count() == 0


def test_listing_with_nothing_saved_says_so(seeded, capsys):
    cli, _ = seeded
    assert cli.main(["list"]) == 0 and "no artifacts saved" in capsys.readouterr().out
